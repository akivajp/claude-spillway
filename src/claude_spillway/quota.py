"""Parse Anthropic's rate-limit headers and decide when to switch backends.

Anthropicのレート制限ヘッダーを解析し、バックエンド切替の要否を判断するモジュール。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import Enum
from html.parser import HTMLParser
from typing import Any

import httpx

#: Reading taken from the rate-limit headers of a relayed response.
#: 中継したレスポンスのレート制限ヘッダーから読み取った観測値。
SOURCE_HEADERS = "headers"

#: Reading taken from the OAuth usage endpoint, which consumes no quota.
#: quotaを消費しないOAuthの使用量エンドポイントから取得した観測値。
SOURCE_USAGE_API = "usage_api"


def parse_timestamp(raw: str | None) -> float | None:
    """Parse a reset timestamp into epoch seconds, or ``None`` if unusable.

    Accepts both epoch seconds and RFC 3339, because the documented
    ``anthropic-ratelimit-*-reset`` headers use RFC 3339 while other sources
    report plain epoch seconds; taking both costs one branch and avoids
    guessing wrong.

    リセット時刻をエポック秒として解釈する。解釈できなければ ``None``。
    公式ドキュメントに記載のある ``anthropic-ratelimit-*-reset`` はRFC 3339
    形式だが、エポック秒で返す経路もあるため両方を受け付ける(分岐1つで済み、
    形式を決め打ちして外すリスクを避けられる)。末尾の ``Z`` はPython 3.11の
    ``fromisoformat`` がそのまま解釈できる。
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


class BackendMode(str, Enum):
    """Which backend requests are currently forwarded to.

    現在リクエストを転送しているバックエンドの種類。
    """

    ANTHROPIC = "anthropic"
    FALLBACK = "fallback"


@dataclass(frozen=True)
class QuotaSnapshot:
    """Usage at a point in time, read from Anthropic's response headers.

    Anthropicのレスポンスヘッダーから読み取った、ある時点での利用状況。
    """

    utilization_5h: float | None
    utilization_7d: float | None
    requests_remaining_ratio: float | None
    tokens_remaining_ratio: float | None
    observed_at: float
    #: Epoch seconds at which each window is fully replenished, when known.
    #: 各ウィンドウが回復し切る時刻(エポック秒)。不明なら None。
    reset_5h: float | None = None
    reset_7d: float | None = None
    #: Where this reading came from, for display and debugging.
    #: この観測値の取得元(表示・デバッグ用)。
    source: str = SOURCE_HEADERS
    #: The weekly allowance for Fable alone - a share of the weekly window that
    #: only Fable requests draw on, which Claude Code calls the "Fable limit".
    #: Anthropic reports it as the ``7d_oi`` window, and only on responses to
    #: Fable requests, so ``observed_at_7d_fable`` says how old the value is:
    #: it is carried over across readings that do not mention it.
    #: Fableだけの週次枠。週次窓のうちFableのリクエストだけが消費する取り分で、
    #: Claude Codeは「Fable limit」と呼ぶ。Anthropicはこれを ``7d_oi`` という窓として、
    #: Fableへのリクエストの応答にだけ載せて返す。そのため値は、それを含まない
    #: 観測をまたいで引き継ぐ。``observed_at_7d_fable`` はその値がいつのものかを示す。
    utilization_7d_fable: float | None = None
    reset_7d_fable: float | None = None
    observed_at_7d_fable: float | None = None

    def rolled_over(self, now: float | None = None) -> QuotaSnapshot:
        """Return this reading with every window past its reset counted as full.

        A reading goes stale when nothing refreshes it - an idle account whose
        stashed token has expired, or one restored from disk after a restart.
        Whatever such a window used to say, it has been replenished since its
        reset time passed, so its utilization becomes 0 and the reset time,
        which no longer describes the current window, is dropped. Returns
        ``self`` when no window has rolled over.

        リセット時刻を過ぎた窓を、満タンに戻ったものとして数えた観測値を返す。
        観測値は、更新する手段が無いと古くなる(控えたトークンが失効した、使われていない
        アカウント。再起動後にディスクから復元したもの)。そうした窓は、古い値が何であれ、
        リセット時刻を過ぎた時点で回復している。そのため使用率を0にし、現在の窓の
        ものではなくなったリセット時刻は外す。どの窓も該当しなければ ``self`` を返す。
        """
        now = time.time() if now is None else now
        changes: dict[str, Any] = {}
        for used_name, reset_name in (
            ("utilization_5h", "reset_5h"),
            ("utilization_7d", "reset_7d"),
            ("utilization_7d_fable", "reset_7d_fable"),
        ):
            reset = getattr(self, reset_name)
            if reset is not None and reset <= now and getattr(self, used_name) is not None:
                changes[used_name] = 0.0
                changes[reset_name] = None
        return replace(self, **changes) if changes else self

    def remaining_ratio(self) -> float | None:
        """Return how much subscription quota is left, as the tightest window.

        The 5-hour and weekly windows are what "running out of quota" means:
        they refill on a schedule Anthropic reports, and once spent there is
        nowhere to go but the other backend.

        ``anthropic-ratelimit-{requests,tokens}-remaining`` are a different
        quantity - short-term buckets that refill continuously - and a low
        reading there means "wait a moment", not "the quota is gone". Mixing
        them in made an ordinary burst look like exhaustion and moved traffic
        off a backend with most of its quota intact, so they are consulted only
        when no window is reported at all, which is the API-key billing case
        where they are the only signal there is.

        The Fable allowance (``utilization_7d_fable``) is left out as well: it
        stops Fable requests only, and every other model keeps working, so
        counting it would fail the whole account over for one model's sake.

        サブスクリプションのquota残量を、最も逼迫している窓の値として返す。
        「quotaを使い切る」とは5時間窓と週次窓のことであり、これらはAnthropicが
        リセット時刻を明示する枠で、尽きたら他のバックエンドへ行くしかない。

        ``anthropic-ratelimit-{requests,tokens}-remaining`` は別物で、継続的に
        補充される短期バケツである。ここが少ないのは「少し待て」であって
        「枠が尽きた」ではない。同一視すると通常のバースト利用が枯渇に見え、
        quotaがほぼ残っているバックエンドからトラフィックを逃がしてしまうため、
        窓が1つも読めない場合(=これらが唯一の信号であるAPIキー課金の場合)に
        限って参照する。

        Fableの枠(``utilization_7d_fable``)も含めない。尽きて止まるのはFableの
        リクエストだけで、他のモデルは動き続ける。これを数えると、1つのモデルの
        ためにアカウント全体をフェイルオーバーさせてしまう。
        """
        windows = [
            1.0 - value
            for value in (self.utilization_5h, self.utilization_7d)
            if value is not None
        ]
        if windows:
            return min(windows)
        buckets = [
            value
            for value in (self.requests_remaining_ratio, self.tokens_remaining_ratio)
            if value is not None
        ]
        return min(buckets) if buckets else None


@dataclass(frozen=True)
class OllamaSnapshot:
    """Ollama Cloud usage, read from the account's settings page or usage endpoint.

    Ollama reports a session window and a weekly window as 0-1 utilization
    ratios, plus a per-model request count. Only the settings page carries
    reset times (``session_reset`` / ``weekly_reset``); the old usage endpoint
    never did, which is what the ``estimated_*`` fields stand in for.

    Ollama Cloudの使用状況(アカウントの設定ページ、または使用量エンドポイントから
    取得)。Ollamaはセッション窓と週次窓を0〜1の使用率で返し、モデル別リクエスト数も
    併せて返す。リセット時刻(``session_reset`` / ``weekly_reset``)は設定ページにしか
    載っておらず、旧来の使用量エンドポイントは一度も返さなかった。``estimated_*`` は
    その代用として推定した値である。
    """

    session_utilization: float | None
    weekly_utilization: float | None
    observed_at: float
    #: Requests per model within the weekly window, most used first.
    #: 週次窓におけるモデル別リクエスト数(多い順)。
    weekly_models: tuple[tuple[str, int], ...] = ()
    #: ESTIMATED reset times, derived by assuming a window started when its
    #: utilization last rose. A rising utilization marks the start of a fresh
    #: window, so "start + window length" bounds when it must reset - the
    #: estimate is a latest-possible-reset, not the true value. ``None`` until
    #: the first rise is observed. Kept separate from Anthropic's reported
    #: resets because only one of the two is a measurement.
    #: 予測リセット時刻。利用率が最後に上昇した時刻を窓の始点とみなし、
    #: 「始点＋窓長」をリセット時刻とみなす。利用率の上昇は新しい窓の始まりを
    #: 意味するため、この予測値は「リセットが確実に済んでいる上限時刻」であり
    #: 真の値ではない。最初の上昇を観測するまで None。
    #: Anthropicの実測値と混同しないよう別フィールドにしている。
    estimated_session_reset: float | None = None
    estimated_weekly_reset: float | None = None
    #: MEASURED reset times (epoch seconds), as rendered on the settings page.
    #: ``None`` when the reading came from somewhere that does not report them.
    #: 実測のリセット時刻(エポック秒)。設定ページに描画された値をそのまま使う。
    #: リセット時刻を返さない取得元から読んだ場合は None。
    session_reset: float | None = None
    weekly_reset: float | None = None

    def rolled_over(self, now: float | None = None) -> OllamaSnapshot:
        """Return this reading with every window past its measured reset counted as full.

        The estimated resets are left out: they are for display only.

        実測のリセット時刻を過ぎた窓を、回復済みとして数えた観測値を返す。
        推定のリセット時刻は表示専用なので使わない。
        """
        now = time.time() if now is None else now
        changes: dict[str, Any] = {}
        for used_name, reset_name in (
            ("session_utilization", "session_reset"),
            ("weekly_utilization", "weekly_reset"),
        ):
            reset = getattr(self, reset_name)
            if reset is not None and reset <= now and getattr(self, used_name) is not None:
                changes[used_name] = 0.0
                changes[reset_name] = None
        return replace(self, **changes) if changes else self

    def remaining_ratio(self) -> float | None:
        """Return the tightest remaining ratio across the known windows.

        既知の窓のうち最も逼迫している残量比率を返す。
        """
        ratios = [
            1.0 - value
            for value in (self.session_utilization, self.weekly_utilization)
            if value is not None
        ]
        return min(ratios) if ratios else None

    def weekly_remaining_ratio(self) -> float | None:
        """Return the weekly headroom alone, used when balancing the two backends.

        週次窓の残量のみを返す。2つのバックエンドを比較する際に用いる。
        """
        if self.weekly_utilization is None:
            return None
        return 1.0 - self.weekly_utilization


#: Ollama's session window is at most five hours and its weekly window at most
#: seven days. If Ollama ever starts reporting true reset times, both this pair
#: and the estimator that feeds on them go away - see .github/TODO.md.
#: Ollamaのセッション窓は最長5時間、週次窓は最長7日。Ollamaが真のリセット時刻を
#: 返すようになったら、このペアとそれを食う推定器は消える(.github/TODO.md 参照)。
OLLAMA_SESSION_WINDOW_SECONDS = 5 * 3600
OLLAMA_WEEKLY_WINDOW_SECONDS = 7 * 24 * 3600


class OllamaResetEstimator:
    """Bound when Ollama's windows must reset, from utilization movements alone.

    A window's utilization cannot fall until the window resets, so the first
    observed rise marks the start of a fresh window: the reading before it
    belonged to a window that had just ended. "That rise + the window's maximum
    length" is therefore the latest the reset could have happened, and the
    current window cannot outlive it. This is an upper bound, not the truth -
    the real reset may be much earlier, which is why every estimate carries a
    tilde in the TUI.

    利用率は窓がリセットされない限り下がらない。したがって最初に観測した上昇は
    新しい窓の始点を示し、その直前の値は直前に終わった窓に属していたことになる。
    「上昇時刻＋窓の最大長」はリセットが起こっていた可能性が確実にある最遅時刻で
    あり、現在の窓がそれを超えて存続することはない。これは上限であり真値ではない。
    そのためTUIではすべて波ダッシュ付きで表示する。
    """

    def __init__(self) -> None:
        # 前回の利用率。上昇検出のために保持する。
        # Previous readings, kept to detect a rise.
        self._prev_session: float | None = None
        self._prev_weekly: float | None = None
        # 最後に立てた予測値。上昇が無い読み取りでも保持する(窓はリセットまで
        # 有効なため、予測値も有効であり続ける)。
        # The last bound we derived, kept across readings that show no rise:
        # the window is still running, so its bound is still the bound.
        self._last_session_reset: float | None = None
        self._last_weekly_reset: float | None = None

    def update(self, snapshot: OllamaSnapshot) -> OllamaSnapshot:
        """Return ``snapshot`` with estimated reset times attached.

        予測リセット時刻を付与したスナップショットを返す。
        """
        session_reset = self._advance(
            prev=self._prev_session,
            current=snapshot.session_utilization,
            now=snapshot.observed_at,
            window_length=OLLAMA_SESSION_WINDOW_SECONDS,
            last_estimate=self._last_session_reset,
        )
        weekly_reset = self._advance(
            prev=self._prev_weekly,
            current=snapshot.weekly_utilization,
            now=snapshot.observed_at,
            window_length=OLLAMA_WEEKLY_WINDOW_SECONDS,
            last_estimate=self._last_weekly_reset,
        )
        self._last_session_reset = session_reset
        self._last_weekly_reset = weekly_reset
        if snapshot.session_utilization is not None:
            self._prev_session = snapshot.session_utilization
        if snapshot.weekly_utilization is not None:
            self._prev_weekly = snapshot.weekly_utilization

        # replace() で他のフィールド(実測リセット時刻など)を落とさずに引き継ぐ。
        # replace() carries every other field (measured resets included) over.
        return replace(
            snapshot,
            estimated_session_reset=session_reset,
            estimated_weekly_reset=weekly_reset,
        )

    def _advance(
        self,
        *,
        prev: float | None,
        current: float | None,
        now: float,
        window_length: float,
        last_estimate: float | None,
    ) -> float | None:
        """Update one window's tracker and return its estimated reset time.

        一つの窓の状態を更新し、予測リセット時刻を返す。
        """
        if current is None:
            # 欠損読み取りでも既存の予測は捨てない。窓は進み続けている。
            # A missing reading does not invalidate an existing bound.
            return last_estimate
        if prev is not None and current > prev:
            # 上昇を検出: 直前の読み値は直前に終わった窓のものだった。
            # A rise: the previous reading belonged to a window that just ended.
            return now + window_length
        if last_estimate is not None and last_estimate >= now + window_length:
            # ありえないほど古い予測は窓長を超えているため、理論上は起こらない。
            # 念のため残す(古い上限のままだと窓が切り替わった後に誤表示する)。
            # A bound older than one window length cannot happen; keep the
            # guard so a stale estimate cannot outlive its own window.
            return None
        # 上昇が観測されるまで、窓の残り時間は未知のままなので予測もしない。
        # Until a rise is seen, how long the window has been running is unknown,
        # so there is nothing to estimate yet.
        return last_estimate


def parse_ollama_usage(payload: dict[str, Any]) -> OllamaSnapshot:
    """Build an :class:`OllamaSnapshot` from the Ollama usage endpoint response.

    Like the Anthropic usage endpoint this is not part of a published API, so
    every field is read defensively and a shape change degrades to "no data".
    The utilization values are already 0-1 ratios here - no percent conversion.

    Ollamaの使用量エンドポイントのレスポンスから :class:`OllamaSnapshot` を作る。
    Anthropic側と同様に公開APIではないため全フィールドを防御的に読み、形が変わって
    も「データなし」に縮退させる。使用率は既に0〜1の比率なので変換は不要。
    """
    limits = payload.get("limits") or {}
    session = limits.get("session") or {}
    weekly = limits.get("weekly") or {}

    models: list[tuple[str, int]] = []
    for entry in weekly.get("models") or []:
        if isinstance(entry, dict) and isinstance(entry.get("request_count"), int):
            models.append((str(entry.get("name", "?")), entry["request_count"]))
    models.sort(key=lambda item: item[1], reverse=True)

    return OllamaSnapshot(
        session_utilization=_ratio(session.get("usage")),
        weekly_utilization=_ratio(weekly.get("usage")),
        observed_at=time.time(),
        weekly_models=tuple(models),
    )


def _ratio(value: Any) -> float | None:
    """Accept a 0-1 utilization value, rejecting anything else.

    0〜1の使用率だけを受け付け、それ以外は None にする。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0.0, min(1.0, float(value)))


#: Meter labels on the settings page. Each meter's track element carries an
#: aria-label of the form "Session usage 1.6% used", which is what is read.
#: 設定ページ上のメーターのlabel。各メーターのトラック要素は
#: "Session usage 1.6% used" 形式の aria-label を持ち、それを読み取る。
_OLLAMA_SESSION_METER = "Session usage"
_OLLAMA_WEEKLY_METER = "Weekly usage"

#: ``aria-label="Session usage 1.6% used"`` からlabelと百分率を取り出す。
#: Pulls the label and the percentage out of that aria-label.
_OLLAMA_METER_RE = re.compile(
    rf"^({_OLLAMA_SESSION_METER}|{_OLLAMA_WEEKLY_METER})\s+([\d.]+)%\s+used$"
)


#: id of the element showing the pay-as-you-go credit balance on that page.
#: 同ページで従量課金クレジットの残高を表示している要素のid。
_OLLAMA_BALANCE_ELEMENT_ID = "extra-usage-balance"

#: "$12.34" から金額を取り出す(桁区切りのカンマは事前に除く)。
#: Pulls the amount out of "$12.34" (thousands separators removed beforehand).
_OLLAMA_BALANCE_RE = re.compile(r"\$\s*(\d+(?:\.\d+)?)")


class _OllamaUsagePageParser(HTMLParser):
    """Extract Ollama's usage meters from the settings page's server-rendered HTML.

    The page is not a published API, so every attribute is read defensively and
    a shape change degrades to missing fields. Only the handful of attributes
    the meters carry is looked at; the rest of the page is ignored.

    設定ページのサーバー側描画HTMLからOllamaの使用率メーターを取り出す。
    ページは公開APIではないため全属性を防御的に読み、形が変われば該当欄が
    欠けるだけに縮退する。参照するのはメーターが持つ少数の属性のみで、
    ページの残りは無視する。
    """

    def __init__(self) -> None:
        super().__init__()
        #: メーターlabelごとの使用率(0〜1)。
        #: Utilization (0-1) per meter label.
        self.utilization: dict[str, float] = {}
        #: メーターlabelごとのリセット時刻(エポック秒)。
        #: Reset time (epoch seconds) per meter label.
        self.reset: dict[str, float] = {}
        #: 週次メーターのセグメントから取ったモデル別リクエスト数。
        #: Per-model request counts, from the weekly meter's segments.
        self.models: dict[str, int] = {}
        #: 従量課金クレジットの残高欄(例: "$0")の文字列。欄が無ければ None。
        #: Text of the pay-as-you-go credit balance (e.g. "$0"); None without one.
        self.balance_text: str | None = None
        # 残高欄の要素の中にいる間だけ True。その間のテキストを balance_text に溜める。
        # True only while inside the balance element, whose text is collected.
        self._in_balance = False
        # 直前に開いたトラック要素のメーターlabel。トラック内のセグメントと、
        # その後に続くリセット時刻の要素を、どのメーターに帰属させるかに使う。
        # The meter of the track most recently opened: segments inside it and
        # the reset element that follows it belong to that meter.
        self._current_meter: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {name: value or "" for name, value in attrs}
        if attributes.get("id") == _OLLAMA_BALANCE_ELEMENT_ID:
            # 残高欄の開始。中身のテキストは handle_data で受け取る。
            # The balance element opens; its text arrives through handle_data.
            self._in_balance = True
            self.balance_text = ""
            return
        if "data-usage-track" in attributes:
            # トラック要素の aria-label から使用率を読む。
            # Read the utilization off the track's aria-label.
            match = _OLLAMA_METER_RE.match(attributes.get("aria-label", "").strip())
            self._current_meter = match.group(1) if match else None
            if match:
                try:
                    self.utilization[match.group(1)] = max(0.0, min(1.0, float(match.group(2)) / 100.0))
                except ValueError:
                    self._current_meter = None
            return
        if "data-usage-segment" in attributes:
            # バー内のセグメントはモデル別の使用量。週次窓の分だけを採る。
            # Segments inside a bar are per-model usage; keep the weekly ones.
            if self._current_meter != _OLLAMA_WEEKLY_METER:
                return
            name = attributes.get("data-model", "")
            raw_requests = attributes.get("data-requests", "")
            if name and raw_requests.isdigit():
                self.models[name] = int(raw_requests)
            return
        if "data-time" in attributes and "local-time" in attributes.get("class", "").split():
            # メーター直後の local-time 要素が「Resets in N」であり、data-time に
            # ISO 8601 (UTC) の正確な時刻を持つ。ページ後方の別の日時で上書き
            # されないよう、メーターごとに最初の1つだけを採る。
            # The local-time element after a meter is its "Resets in N", with the
            # exact ISO 8601 (UTC) time in data-time. Only the first one per
            # meter counts, so later dates on the page cannot overwrite it.
            moment = parse_timestamp(attributes["data-time"])
            if moment is not None and self._current_meter is not None:
                self.reset.setdefault(self._current_meter, moment)

    def handle_data(self, data: str) -> None:
        if self._in_balance and self.balance_text is not None:
            self.balance_text += data

    def handle_endtag(self, tag: str) -> None:
        # 残高欄は入れ子を持たない単一のspanなので、最初の終了タグで閉じる。
        # The balance element is a single span with no children, so the first
        # end tag closes it.
        self._in_balance = False

    def snapshot(self, observed_at: float) -> OllamaSnapshot | None:
        """Build the snapshot, or ``None`` when no meter was found.

        スナップショットを作る。メーターが1つも見つからなければ ``None``。
        """
        if not self.utilization:
            return None
        models = sorted(self.models.items(), key=lambda item: item[1], reverse=True)
        return OllamaSnapshot(
            session_utilization=self.utilization.get(_OLLAMA_SESSION_METER),
            weekly_utilization=self.utilization.get(_OLLAMA_WEEKLY_METER),
            observed_at=observed_at,
            weekly_models=tuple(models),
            session_reset=self.reset.get(_OLLAMA_SESSION_METER),
            weekly_reset=self.reset.get(_OLLAMA_WEEKLY_METER),
        )


def parse_ollama_usage_page(html: str, observed_at: float | None = None) -> OllamaSnapshot | None:
    """Read Ollama's usage meters out of the settings page's HTML.

    Returns ``None`` when the page carries no usable meter, which is how a
    redirect to the sign-in page (expired session) or a redesign shows up.

    設定ページのHTMLからOllamaの使用率メーターを読み取る。使用可能なメーターが
    無い場合(セッション失効によるサインインへのリダイレクト、デザイン変更)は
    ``None`` を返す。
    """
    parser = _OllamaUsagePageParser()
    try:
        parser.feed(html)
    except Exception:  # noqa: BLE001  # html.parser は奇形入力で例外を投げうる
        # 解析に失敗しても「データなし」で縮退させる。ページの性質上、
        # 奇形HTMLでパーサが落ちるよりも無い方がマシである。
        # A parse failure degrades to "no data"; for a scraped page that beats
        # crashing on malformed markup.
        return None
    return parser.snapshot(observed_at if observed_at is not None else time.time())


def parse_ollama_credit_balance(html: str) -> float | None:
    """Read the pay-as-you-go credit balance (USD) off the settings page.

    Returns ``None`` when the page shows no balance or it cannot be read as a
    number. Together with the absence of usage meters, a balance of zero is how
    an account with nothing to spend shows up.

    設定ページから従量課金クレジットの残高(USD)を読む。残高欄が無い場合や
    数値として読めない場合は ``None``。使用率メーターが無く、かつ残高が0である
    ことが、「使える枠が何も無いアカウント」の見え方である。
    """
    parser = _OllamaUsagePageParser()
    try:
        parser.feed(html)
    except Exception:  # noqa: BLE001  # html.parser は奇形入力で例外を投げうる
        return None
    if parser.balance_text is None:
        return None
    match = _OLLAMA_BALANCE_RE.search(parser.balance_text.replace(",", ""))
    return float(match.group(1)) if match else None


def _parse_float(headers: httpx.Headers, name: str) -> float | None:
    raw = headers.get(name)
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _clamped_ratio(value: float) -> float:
    """Pin a utilization reading into 0..1.

    Anthropic reports utilization above 1.0 when a window is overdrawn — the
    source of the "-12% remaining" the TUI showed. There is nothing left in a
    window like that, so clamping to exactly 1.0 (i.e. 0 remaining) both fixes
    the display and makes the ordinary threshold logic treat it as exhausted,
    which it is.

    利用率を0〜1に収める。窓が枠超過した場合、Anthropicは1.0超の値を返す
    (TUIに表示されていた「残量-12%」の原因)。こうした窓には残量が無いため、
    厳密に1.0(=残量0)へクランプすることで表示が直るだけでなく、通常の閾値判定が
    その窓を枯渇扱いにする。実際に枯渇しているのだから、それが正しい。
    """
    return max(0.0, min(1.0, value))


def _parse_remaining_ratio(
    headers: httpx.Headers, remaining_name: str, limit_name: str
) -> float | None:
    remaining = _parse_float(headers, remaining_name)
    limit = _parse_float(headers, limit_name)
    if remaining is None or limit is None or limit <= 0:
        return None
    # remaining/limit は0超になりうる(枠超過)ためクランプする。
    # The ratio can exceed 1 when a window is overdrawn, so clamp it.
    return _clamped_ratio(remaining / limit)


#: Header prefix of the window Claude Code labels "Fable limit". ``oi`` stands
#: for "overage included": the models whose use counts against a share of the
#: weekly window set aside for them, which at present means Fable.
#: Claude Codeが「Fable limit」と表示する窓のヘッダー接頭辞。``oi`` は
#: "overage included" の略で、週次窓のうち専用に取り置かれた分を消費するモデル群
#: (現時点ではFable)を指す。
_FABLE_HEADER_PREFIX = "anthropic-ratelimit-unified-7d_oi"

#: The same window's key in the OAuth usage endpoint's payload.
#: 同じ窓の、OAuth使用量エンドポイントの応答におけるキー。
_FABLE_USAGE_KEY = "seven_day_overage_included"


def parse_quota_headers(headers: httpx.Headers) -> QuotaSnapshot:
    """Build a :class:`QuotaSnapshot` from Anthropic API response headers.

    Claude Code on a subscription (Pro/Max/Team) receives
    ``anthropic-ratelimit-unified-{5h,7d}-utilization``, while API-key billing
    receives ``anthropic-ratelimit-{requests,tokens}-*``. Both are supported;
    only the headers that are actually present get read.

    サブスクリプション(Pro/Max/Team)経由のClaude Codeでは
    ``anthropic-ratelimit-unified-{5h,7d}-utilization`` が、
    APIキー課金の場合は ``anthropic-ratelimit-{requests,tokens}-*`` が
    それぞれ付与される。両方に対応し、存在するものだけを読み取る。
    """
    fable_raw = _parse_float(headers, f"{_FABLE_HEADER_PREFIX}-utilization")
    fable = None if fable_raw is None else _clamped_ratio(fable_raw)
    return QuotaSnapshot(
        # 利用率ヘッダーは枠超過で1.0を超えてくるため、ここでクランプする。
        # Utilization headers exceed 1.0 when a window is overdrawn; clamp here.
        utilization_5h=(
            None
            if (v := _parse_float(headers, "anthropic-ratelimit-unified-5h-utilization")) is None
            else _clamped_ratio(v)
        ),
        utilization_7d=(
            None
            if (v := _parse_float(headers, "anthropic-ratelimit-unified-7d-utilization")) is None
            else _clamped_ratio(v)
        ),
        requests_remaining_ratio=_parse_remaining_ratio(
            headers,
            "anthropic-ratelimit-requests-remaining",
            "anthropic-ratelimit-requests-limit",
        ),
        tokens_remaining_ratio=_parse_remaining_ratio(
            headers,
            "anthropic-ratelimit-tokens-remaining",
            "anthropic-ratelimit-tokens-limit",
        ),
        observed_at=time.time(),
        reset_5h=parse_timestamp(headers.get("anthropic-ratelimit-unified-5h-reset")),
        reset_7d=parse_timestamp(headers.get("anthropic-ratelimit-unified-7d-reset")),
        source=SOURCE_HEADERS,
        # Fableだけの週次枠。Fableへのリクエストの応答にしか付かない。
        # The Fable-only weekly allowance; present on responses to Fable requests only.
        utilization_7d_fable=fable,
        reset_7d_fable=parse_timestamp(headers.get(f"{_FABLE_HEADER_PREFIX}-reset")),
        observed_at_7d_fable=None if fable is None else time.time(),
    )


def _percent_to_ratio(value: Any) -> float | None:
    """Convert a 0-100 utilization percentage into a 0-1 ratio.

    The usage endpoint reports utilization as a percentage while the headers
    report it as a ratio. Mixing the two silently misreads quota by 100x, so
    the conversion is done once, here.

    0〜100のパーセント表記の使用率を0〜1の比率へ変換する。
    使用量エンドポイントはパーセント、ヘッダーは比率で返すため、混同すると
    100倍ずれた値を静かに読み違える。変換はここ1箇所に集約する。
    """
    if not isinstance(value, (int, float)):
        return None
    return max(0.0, min(1.0, float(value) / 100.0))


def parse_usage_payload(payload: dict[str, Any]) -> QuotaSnapshot:
    """Build a :class:`QuotaSnapshot` from the OAuth usage endpoint response.

    The endpoint is the one Claude Code itself reads for ``/usage``. It is not
    part of the published API, so treat a change of shape as "no data" rather
    than an error: every field is read defensively.

    OAuthの使用量エンドポイントのレスポンスから :class:`QuotaSnapshot` を作る。
    Claude Code自身が ``/usage`` で参照しているものと同じだが、公開APIでは
    ないため、形が変わった場合はエラーではなく「データなし」として扱えるよう
    全フィールドを防御的に読む。
    """
    five_hour = payload.get("five_hour") or {}
    seven_day = payload.get("seven_day") or {}
    # Fableだけの週次枠。この応答に載るかどうかは保証されていないため、
    # あれば読む、無ければ空欄のままにする。
    # The Fable-only weekly allowance. Whether this payload carries it is not
    # guaranteed: read it when present, leave it blank otherwise.
    fable_window = payload.get(_FABLE_USAGE_KEY)
    fable_window = fable_window if isinstance(fable_window, dict) else {}
    fable = _percent_to_ratio(fable_window.get("utilization"))
    return QuotaSnapshot(
        utilization_5h=_percent_to_ratio(five_hour.get("utilization")),
        utilization_7d=_percent_to_ratio(seven_day.get("utilization")),
        # 使用量エンドポイントはリクエスト数/トークン数の枠を返さない。
        # The usage endpoint reports no request/token allowances.
        requests_remaining_ratio=None,
        tokens_remaining_ratio=None,
        observed_at=time.time(),
        reset_5h=parse_timestamp(five_hour.get("resets_at")),
        reset_7d=parse_timestamp(seven_day.get("resets_at")),
        source=SOURCE_USAGE_API,
        utilization_7d_fable=fable,
        reset_7d_fable=parse_timestamp(fable_window.get("resets_at")),
        observed_at_7d_fable=None if fable is None else time.time(),
    )


#: Why Ollama cannot serve as the failover target at all (as opposed to merely
#: being low on quota). While one of these holds, the proxy never fails over
#: and the monitoring views hide the Ollama side.
#:   not_configured   : no ``ollama.api_key``
#:   no_allocation    : the settings page shows no usage meters and a zero balance
#:   payment_required : an inference request was answered with HTTP 402
#: Ollamaがフェイルオーバー先としてそもそも使えない理由(quotaが少ないだけの
#: 状態とは別)。いずれかに該当する間、プロキシはフェイルオーバーせず、
#: 監視画面もOllama側を表示しない。
#:   not_configured   : ``ollama.api_key`` が未設定
#:   no_allocation    : 設定ページに使用率メーターが無く、残高も0
#:   payment_required : 推論リクエストにHTTP 402が返った
OLLAMA_UNAVAILABLE_REASONS = ("not_configured", "no_allocation", "payment_required")

#: How long a 402 keeps Ollama off-limits before it is tried again. A retry
#: costs one rejected request, which the proxy re-sends to Anthropic anyway.
#: 402を受けてからOllamaを再び試すまでの時間。再試行のコストは拒否される
#: リクエスト1件のみで、それもプロキシがAnthropicへ送り直す。
OLLAMA_PAYMENT_RETRY_SECONDS = 3600.0


@dataclass
class OllamaState:
    """What is known about Ollama, shared by every account's tracker.

    Anthropic's quota belongs to an account, but the failover target is one
    Ollama account whatever Claude account a request came from. Each tracker
    therefore holds a reference to the same instance of this, so a reading or a
    failure learned through one account is seen by all of them.

    Ollamaについて分かっていること。全アカウントのトラッカーで共有する。
    Anthropicのquotaはアカウントごとのものだが、フェイルオーバー先のOllamaは、
    リクエストがどのClaudeアカウントから来ても同じ1つである。そのため各トラッカーは
    このインスタンスを参照で共有し、あるアカウント経由で得た観測値や失敗を
    すべてのアカウントが参照できるようにする。
    """

    #: 直近の使用状況。未取得、または使えないと判定された間は None。
    #: The latest usage reading; None before one arrives or while unusable.
    snapshot: OllamaSnapshot | None = None
    #: 連続失敗を受けて、この時刻まではOllamaを使わない。
    #: Ollama is off-limits until this time, after a burst of failures.
    blocked_until: float = 0.0
    #: Ollamaがそもそも使えない間の理由(:data:`OLLAMA_UNAVAILABLE_REASONS`)と、
    #: その判定が失効する時刻(``None`` なら別の観測で覆るまで)。
    #: One of :data:`OLLAMA_UNAVAILABLE_REASONS` while Ollama cannot be used at
    #: all, with the time the mark lapses (``None`` = until a reading says
    #: otherwise).
    unavailable_reason: str | None = None
    unavailable_until: float | None = None


class RoutingPolicy(str, Enum):
    """How to choose between the two backends while neither is critical.

    どちらも逼迫していない状況で、2つのバックエンドをどう選ぶか。
    """

    #: Stay on Anthropic until it runs low, then fall over. The original behaviour.
    #: Anthropicが逼迫するまで使い続け、逼迫したら切り替える。従来の挙動。
    ANTHROPIC_FIRST = "anthropic_first"
    #: Spread load by preferring whichever side has more of its weekly window left.
    #: 週次窓の残量が多い方を優先して負荷を分散する。
    WEEKLY_BALANCE = "weekly_balance"
    #: Prefer whichever side can serve longer relative to how long is left in its
    #: windows - the escape hatch for a backend that is burning its quota faster
    #: than its reset will allow.
    #: 窓の残り時間に対してどちらが長く捌けるかを比べ、リセットまでに使い切りそうな
    #: 側を避けるための安全弁。
    BURN_RATE_BALANCE = "burn_rate_balance"
    #: Prefer whichever side has more left in its tightest window. A backend can
    #: only be used until the first of its windows runs out, so the least left
    #: among them is its real headroom; windows without a reading are left out.
    #: 最も逼迫した窓の残量が多い側を優先する。バックエンドは、最初に尽きる窓までしか
    #: 使えないので、各窓の残量のうち最小のものが実質の余裕である。観測値の無い窓は
    #: 計算から外す。
    MOST_HEADROOM = "most_headroom"


class QuotaTracker:
    """State machine holding the current backend mode and the routing decision.

    Keeping fallback_threshold_pct and recovery_threshold_pct apart creates
    hysteresis, which stops the mode from flapping while the remaining ratio
    hovers around a single threshold. The same idea guards the balancing policy
    (a margin) and the reverse failover (a cooldown).

    現在のバックエンドモードを保持し、ルーティングを判断する状態機械。
    fallback_threshold_pct と recovery_threshold_pct の間にヒステリシスを
    設けることで、残量が閾値付近で微振動して頻繁に切り替わる(flapping)のを防ぐ。
    同じ考え方をバランシング(マージン)と逆フェイルオーバー(クールダウン)にも
    適用している。
    """

    def __init__(
        self,
        fallback_threshold_pct: float,
        recovery_threshold_pct: float,
        policy: RoutingPolicy = RoutingPolicy.ANTHROPIC_FIRST,
        ollama_min_remaining_pct: float = 5.0,
        balance_session_floor_pct: float = 50.0,
        balance_margin_pct: float = 10.0,
        anthropic_priority_weight: float = 1.1,
        ollama_failure_threshold: int = 5,
        reverse_failover_min_5h_pct: float = 10.0,
        reverse_failover_cooldown_seconds: float = 300.0,
        ollama_state: OllamaState | None = None,
    ) -> None:
        if recovery_threshold_pct <= fallback_threshold_pct:
            raise ValueError(
                "recovery_threshold_pct must be greater than fallback_threshold_pct "
                f"(got fallback={fallback_threshold_pct}, recovery={recovery_threshold_pct})"
            )
        self._fallback_threshold = fallback_threshold_pct / 100.0
        self._recovery_threshold = recovery_threshold_pct / 100.0
        self._policy = policy
        self._ollama_min_remaining = ollama_min_remaining_pct / 100.0
        self._balance_session_floor = balance_session_floor_pct / 100.0
        self._balance_margin = balance_margin_pct / 100.0
        # バーンレート均衡でのAnthropic側の優先重み。1.0なら同等扱い。
        # Anthropic's weight in the burn-rate comparison; 1.0 means neutral.
        self._anthropic_weight = anthropic_priority_weight
        self._ollama_failure_threshold = ollama_failure_threshold
        self._reverse_min_5h = reverse_failover_min_5h_pct / 100.0
        self._reverse_cooldown = reverse_failover_cooldown_seconds

        #: Ollama側の状態。複数アカウントを扱う場合は、全トラッカーで同じ
        #: インスタンスを共有する(指定が無ければこのトラッカー専用に作る)。
        #: Ollama's side of the picture. With several accounts every tracker
        #: shares one instance; without one given, this tracker gets its own.
        self._ollama = ollama_state if ollama_state is not None else OllamaState()

        self.mode: BackendMode = BackendMode.ANTHROPIC
        self.last_snapshot: QuotaSnapshot | None = None
        self.last_switch_at: float = time.time()
        #: Why the current mode was chosen, for the status endpoint and the TUI.
        #: 現在のモードを選んだ理由(status APIとTUIでの表示用)。
        self.last_reason: str = "initial"
        #: True while the latest Anthropic fact is a 429. Rate-limit rejections
        #: carry no utilization headers, so without this flag "no data" would
        #: keep the proxy parked on a backend that refuses every request. The
        #: flag stands in for a reading until one with real numbers arrives.
        #: 直近のAnthropic側の事実が429である間立つフラグ。レート制限の拒否応答に
        #: は使用率ヘッダーが載らないため、このフラグが無いと「データなし」のまま
        #: 全リクエストを拒否し続けるバックエンドに留まってしまう。実数値の観測が
        #: 届くまでの代用として機能する。
        self._anthropic_rate_limited: bool = False

    @property
    def policy(self) -> RoutingPolicy:
        return self._policy

    # ------------------------------------------------------------------
    # Ollama側の状態は共有オブジェクトに置き、従来の属性名のまま読み書きできる
    # ようにする(判定ロジックと既存の呼び出し側を変えないため)。
    # Ollama's state lives in the shared object; the old attribute names keep
    # working so the decision logic and existing callers stay as they were.
    # ------------------------------------------------------------------

    @property
    def ollama_snapshot(self) -> OllamaSnapshot | None:
        """The latest Ollama reading, shared across accounts.

        直近のOllamaの観測値(全アカウント共有)。
        """
        return self._ollama.snapshot

    @ollama_snapshot.setter
    def ollama_snapshot(self, value: OllamaSnapshot | None) -> None:
        self._ollama.snapshot = value

    @property
    def _ollama_blocked_until(self) -> float:
        return self._ollama.blocked_until

    @_ollama_blocked_until.setter
    def _ollama_blocked_until(self, value: float) -> None:
        self._ollama.blocked_until = value

    @property
    def _ollama_unavailable_reason(self) -> str | None:
        return self._ollama.unavailable_reason

    @_ollama_unavailable_reason.setter
    def _ollama_unavailable_reason(self, value: str | None) -> None:
        self._ollama.unavailable_reason = value

    @property
    def _ollama_unavailable_until(self) -> float | None:
        return self._ollama.unavailable_until

    @_ollama_unavailable_until.setter
    def _ollama_unavailable_until(self, value: float | None) -> None:
        self._ollama.unavailable_until = value

    def reevaluate(self) -> BackendMode:
        """Re-decide the backend from what is already known.

        For when the shared Ollama state was changed through another account's
        tracker: this one has no new reading of its own, but its decision may
        no longer hold.

        既知の情報だけでバックエンドを再判定する。共有しているOllamaの状態が
        別アカウントのトラッカー経由で変わった場合に使う。このトラッカー自身に
        新しい観測は無いが、判定は変わりうるため。
        """
        return self._reevaluate()

    def observe(self, snapshot: QuotaSnapshot) -> BackendMode:
        """Take in a new Anthropic reading and re-decide the backend.

        A reading with actual numbers outranks a 429: it is newer evidence
        about the same window, so the rate-limit flag retires once one shows
        up. Header-less snapshots (a relayed 429, a failed probe) leave the
        flag alone - they say nothing either way.

        新しいAnthropicの観測値を取り込み、バックエンドを再判定する。
        実数値のある観測は429より新しい証拠であるため、実数値が届いた時点で
        レート制限フラグは役目を終える。ヘッダーの無い観測(中継された429、
        失敗したプローブ)はどちらとも言えないため、フラグには触れない。
        """
        previous = self.last_snapshot
        if (
            snapshot.remaining_ratio() is None
            and previous is not None
            and previous.remaining_ratio() is not None
        ):
            # 残量の載っていない応答(429・5xx・529など)は、残量について何も語らない。
            # 直前の観測値を消すと、表示が空になるうえ、リセット時刻も失われて
            # roll_over() で回復に気づけなくなる。Fableの枠だけが載っていれば取り込む。
            # A response without headroom (a 429, 5xx, 529, ...) says nothing about
            # it. Dropping the last reading would blank the views and lose the
            # reset times roll_over() needs to notice recovery. Only the Fable
            # allowance is taken from it, when it has one.
            if snapshot.utilization_7d_fable is None:
                snapshot = previous
            else:
                snapshot = replace(
                    previous,
                    utilization_7d_fable=snapshot.utilization_7d_fable,
                    reset_7d_fable=snapshot.reset_7d_fable,
                    observed_at_7d_fable=snapshot.observed_at_7d_fable,
                )
            self.last_snapshot = snapshot
            return self._reevaluate()
        if (
            snapshot.utilization_7d_fable is None
            and previous is not None
            and previous.utilization_7d_fable is not None
            and (previous.reset_7d_fable is None or previous.reset_7d_fable > time.time())
        ):
            # Fableの枠はFableへのリクエストの応答にしか載らない。他のモデルの応答で
            # 消してしまわないよう、直近の値を引き継ぐ。ただしリセット時刻を過ぎた値は
            # もう正しくないので引き継がない。
            # The Fable allowance only arrives on responses to Fable requests.
            # Carry the last value over so another model's response does not
            # erase it - but not past its reset, after which it is no longer true.
            snapshot = replace(
                snapshot,
                utilization_7d_fable=previous.utilization_7d_fable,
                reset_7d_fable=previous.reset_7d_fable,
                observed_at_7d_fable=previous.observed_at_7d_fable,
            )
        self.last_snapshot = snapshot
        if snapshot.remaining_ratio() is not None:
            self._anthropic_rate_limited = False
        return self._reevaluate()

    def roll_over(self, now: float | None = None) -> BackendMode:
        """Count windows past their reset as replenished, and re-decide if any were.

        Called before the reading is used or shown, so that an account nobody
        has refreshed does not stay stuck on numbers from a window that is
        over - in particular, stuck in fallback after its quota came back.

        リセット時刻を過ぎた窓を回復済みとして数え、該当があれば再判定する。
        観測値を使う前・表示する前に呼ぶ。誰も更新していないアカウントが、終わった
        窓の数値のまま(とりわけ、quotaが戻ったのにフォールバックのまま)居座らない
        ようにするためである。
        """
        if self.last_snapshot is None:
            return self.mode
        rolled = self.last_snapshot.rolled_over(now)
        if rolled is self.last_snapshot:
            return self.mode
        return self.observe(rolled)

    @property
    def ollama_unavailable_reason(self) -> str | None:
        """Why Ollama cannot be used at all, or ``None`` while it can.

        Ollamaがそもそも使えない理由。使える間は ``None``。
        """
        if (
            self._ollama_unavailable_until is not None
            and time.time() >= self._ollama_unavailable_until
        ):
            # 期限付きの判定(402)が失効した。次のフェイルオーバーで試し直す。
            # A timed mark (402) has lapsed; the next failover tries again.
            self._ollama_unavailable_reason = None
            self._ollama_unavailable_until = None
        return self._ollama_unavailable_reason

    def mark_ollama_unavailable(
        self, reason: str, retry_after_seconds: float | None = None
    ) -> BackendMode:
        """Record that Ollama cannot serve at all, and go back to Anthropic.

        The last usage reading is dropped with it: it describes an allowance
        the account no longer has, and keeping it would leave a stale number on
        screen and in the routing decision.

        Ollamaがそもそも使えないことを記録し、Anthropicへ戻す。
        直前の使用率の観測値も同時に捨てる。もう存在しない利用枠についての値で
        あり、残しておくと古い数値が画面にもルーティング判断にも居座るため。
        """
        self._ollama_unavailable_reason = reason
        self._ollama_unavailable_until = (
            time.time() + retry_after_seconds if retry_after_seconds is not None else None
        )
        self.ollama_snapshot = None
        return self._reevaluate()

    def observe_ollama(self, snapshot: OllamaSnapshot) -> BackendMode:
        """Take in a new Ollama reading and re-decide the backend.

        A reading with usage meters proves the account has an allowance again,
        so it retires a ``no_allocation`` mark. A 402 mark is left to lapse on
        its own: meters and a 402 can coexist (a model outside the plan), and
        clearing it here would send the next request straight back into it.

        新しいOllamaの観測値を取り込み、バックエンドを再判定する。
        使用率メーターが読めたことは利用枠が戻った証拠なので、``no_allocation``
        の判定を解除する。402による判定は時間で失効させる。メーターと402は両立し
        うる(プラン外のモデル等)ため、ここで解除すると次のリクエストが同じ402を
        踏みに行ってしまう。
        """
        self.ollama_snapshot = snapshot
        if self._ollama_unavailable_reason == "no_allocation":
            self._ollama_unavailable_reason = None
            self._ollama_unavailable_until = None
        return self._reevaluate()

    def note_anthropic_rate_limited(self) -> BackendMode:
        """Record that Anthropic answered 429, then re-decide the backend.

        A 429 means one of Anthropic's windows is spent, so the traffic has
        somewhere better to go - but only if Ollama can take it, which the
        re-evaluation below decides. Until a reading with real numbers lands,
        the flagged state counts Anthropic as having nothing left.

        Anthropicが429を返したことを記録し、バックエンドを再判定する。
        429はいずれかの窓が使い切ったことを意味するため、行き先があるなら
        そちらへ移るべきだが、移れるかどうかはOllama側の残量次第であり、
        その判定は下の再評価に委ねる。実数値の観測が届くまで、Anthropicは
        残量0として扱う。
        """
        self._anthropic_rate_limited = True
        return self._reevaluate()

    def note_ollama_failures(self, consecutive_failures: int) -> BackendMode:
        """React to Ollama failing repeatedly by going back to Anthropic.

        Ollama Cloud can get slow or fail outright when a model is busy, and a
        proxy that keeps sending there is worse than one that spends a little
        Anthropic quota. Only worth doing while Anthropic has enough of its 5h
        window left to actually serve the traffic.

        Ollamaが連続で失敗した場合にAnthropicへ戻す。
        Ollama Cloudは特定モデルへのアクセス集中時に遅延したり失敗したりする。
        そこへ送り続けるくらいならAnthropicのquotaを少し使う方が良い。ただし
        Anthropicの5時間窓に実際に捌けるだけの残量がある場合に限る。
        """
        if consecutive_failures < self._ollama_failure_threshold:
            return self.mode
        # 見送るのは「Anthropicも捌けない」と実測できている場合だけにする。
        # 以前は429フラグが立っているだけで、あるいは一度も観測できていない
        # だけで見送っていた。その結果、失敗し続けるOllamaに縛り付けられ、
        # 抜け出せなくなっていた。確実に失敗している相手より、未知あるいは
        # 一時的に拒否しているだけかもしれない相手を試す方が良い。
        # Stand down only when Anthropic is *measured* as unable to serve.
        # Previously a raised 429 flag - or simply never having read Anthropic
        # at all - was enough to stay, which pinned the proxy to an Ollama that
        # was failing every request. Trying a backend that is unknown, or that
        # may only be rejecting briefly, beats one that is certainly failing.
        remaining_5h = self._anthropic_window(anthropic_5h=True)
        if (
            remaining_5h is not None
            and remaining_5h < self._reverse_min_5h
            and not self._anthropic_rate_limited
        ):
            # 逃げ先が無いことが分かっているため、無理に切り替えず現状を維持する。
            # Nowhere better to go, and we know it; staying put beats thrashing.
            return self.mode
        self._ollama_blocked_until = time.time() + self._reverse_cooldown
        if self.mode is BackendMode.FALLBACK:
            self._switch_to(BackendMode.ANTHROPIC, "ollama_failures")
        return self.mode

    # ------------------------------------------------------------------
    # 判定ロジック / decision logic
    # ------------------------------------------------------------------

    def _reevaluate(self) -> BackendMode:
        now = time.time()
        ollama_remaining = (
            self.ollama_snapshot.remaining_ratio() if self.ollama_snapshot is not None else None
        )
        anthropic_remaining = (
            self.last_snapshot.remaining_ratio() if self.last_snapshot is not None else None
        )
        if self._anthropic_rate_limited:
            # 429は実測ヘッダーより新しい「枯渇」の証拠。実数値が届くまで残0扱い。
            # A 429 is newer exhaustion evidence than any header reading; count
            # Anthropic as empty until one with real numbers lands.
            anthropic_remaining = 0.0

        # 1. Guards that rule Ollama out entirely.
        #    Ollamaを使えなくする条件(最優先)。
        if self.ollama_unavailable_reason is not None:
            # 未設定・利用枠なし・402。Anthropicの残量がどうであれ行き先にならない。
            # Not configured, no allowance, or 402: not a destination, whatever
            # Anthropic's headroom is.
            return self._ensure(BackendMode.ANTHROPIC, "ollama_unavailable")
        if now < self._ollama_blocked_until:
            return self._ensure(BackendMode.ANTHROPIC, "ollama_cooldown")
        # Below Ollama's floor, stand down while Anthropic reads at least as
        # well. The tie matters: when a 429 has pinned Anthropic to zero and
        # Ollama is measured at zero, the two are not equally bad. Ollama's
        # zero is a measurement of a window that will not turn over for days;
        # Anthropic's is a flag raised by a single rejection that may well be a
        # short-term limit clearing in seconds. Sending traffic to the one that
        # is certainly out, over the one that is merely suspected, is never right.
        # Ollamaが下限を下回る場合、Anthropicが同等以上に読めていれば使用を断念する。
        # 同値の扱いが重要である。429でAnthropicを0扱いにしている状態とOllamaの
        # 実測0%は、同じ0でも意味が違う。Ollamaの0%は数日変わらない窓の実測値だが、
        # Anthropicの0はたった1回の拒否から立てたフラグであり、数秒で解ける短期制限
        # かもしれない。確実に枯渇している方を、疑わしいだけの方より優先して選ぶ
        # 理由はない。
        if (
            ollama_remaining is not None
            and ollama_remaining < self._ollama_min_remaining
            and anthropic_remaining is not None
            and anthropic_remaining >= ollama_remaining
        ):
            return self._ensure(BackendMode.ANTHROPIC, "ollama_exhausted")

        if anthropic_remaining is None:
            # Nothing observed yet; keep whatever we are doing.
            # まだ何も観測できていないため現状維持。
            return self.mode

        # 2. Hard guard: Anthropic is critically low, so fail over regardless of policy.
        #    ハードガード: Anthropicが逼迫しているため、ポリシーに関係なく切り替える。
        if anthropic_remaining < self._fallback_threshold:
            reason = (
                "anthropic_rate_limited" if self._anthropic_rate_limited else "anthropic_low"
            )
            return self._ensure(BackendMode.FALLBACK, reason)

        # 3. Policy, applied only while neither side is critical.
        #    ポリシー適用(どちらも逼迫していない場合のみ)。
        if self._policy is RoutingPolicy.WEEKLY_BALANCE:
            target = self._weekly_balance_target()
            if target is not None:
                return self._ensure(target, "weekly_balance")
        elif self._policy is RoutingPolicy.BURN_RATE_BALANCE:
            target = self._burn_rate_target()
            if target is not None:
                return self._ensure(target, "burn_rate_balance")
        elif self._policy is RoutingPolicy.MOST_HEADROOM:
            target = self._most_headroom_target()
            if target is not None:
                return self._ensure(target, "most_headroom")

        # 4. Hysteresis: come back to Anthropic once it has recovered enough.
        #    ヒステリシス: 十分に回復したらAnthropicへ戻す。
        if self.mode is BackendMode.FALLBACK and anthropic_remaining >= self._recovery_threshold:
            return self._ensure(BackendMode.ANTHROPIC, "anthropic_recovered")
        return self.mode

    def _weekly_balance_target(self) -> BackendMode | None:
        """Pick the side with more weekly headroom, or ``None`` if not applicable.

        Only engages while both short windows are comfortable - balancing is
        about spending the weekly budget evenly, not about rescuing a backend
        that is about to run out right now. The margin provides the hysteresis:
        we only move if the other side is meaningfully better off.

        週次残量が多い方を返す。適用できない場合は ``None``。
        短い窓が両方とも十分に余裕がある間だけ働く。バランシングは週次予算を
        均す仕組みであって、いま枯渇しかけている側を救うためのものではないため。
        マージンがヒステリシスの役割を果たし、相手側が有意に余裕がある場合のみ
        切り替える。
        """
        if self.ollama_snapshot is None or self.last_snapshot is None:
            return None
        anthropic_session = self._anthropic_window(anthropic_5h=True)
        ollama_session = (
            None
            if self.ollama_snapshot.session_utilization is None
            else 1.0 - self.ollama_snapshot.session_utilization
        )
        if anthropic_session is None or ollama_session is None:
            return None
        if anthropic_session < self._balance_session_floor or ollama_session < self._balance_session_floor:
            return None

        anthropic_weekly = self._anthropic_window(anthropic_5h=False)
        ollama_weekly = self.ollama_snapshot.weekly_remaining_ratio()
        if anthropic_weekly is None or ollama_weekly is None:
            return None

        if self.mode is BackendMode.ANTHROPIC:
            current, other, other_mode = anthropic_weekly, ollama_weekly, BackendMode.FALLBACK
        else:
            current, other, other_mode = ollama_weekly, anthropic_weekly, BackendMode.ANTHROPIC
        return other_mode if other - current >= self._balance_margin else self.mode

    def _most_headroom_target(self) -> BackendMode | None:
        """Pick the side whose tightest window has more left, or ``None`` if unknown.

        Each side is reduced to one number - the least left among its windows
        that have a reading (Anthropic: 5-hour and weekly; Ollama: session and
        weekly, or the weekly alone when that is all there is). The Fable-only
        allowance is not part of Anthropic's number: Ollama cannot stand in for
        Fable, so it must not move other models' traffic. Anthropic's number is
        weighted up, and the other side has to be ahead by the margin, so
        near-parity neither oscillates nor leaves the subscription unused.

        最も逼迫した窓の残量が多い側を返す。不明なら ``None``。
        双方を1つの数値に畳む。観測値のある窓のうち残量が最小のものである
        (Anthropic: 5時間窓と週次窓。Ollama: セッション窓と週次窓。週次窓しか
        無ければそれだけ)。Fableだけの枠はAnthropic側の数値に含めない。OllamaはFableの
        代わりにならないので、他のモデルのトラフィックを動かす理由にしてはならない。
        Anthropic側には重みを掛け、相手側がマージン以上に優っている場合のみ切り替える。
        拮抗時に振動せず、サブスクリプションの枠も余らせないためである。
        """
        if self.ollama_snapshot is None or self.last_snapshot is None:
            return None
        anthropic = self.last_snapshot.remaining_ratio()
        ollama = self.ollama_snapshot.remaining_ratio()
        if anthropic is None or ollama is None:
            return None
        anthropic *= self._anthropic_weight
        if self.mode is BackendMode.ANTHROPIC:
            current, other, other_mode = anthropic, ollama, BackendMode.FALLBACK
        else:
            current, other, other_mode = ollama, anthropic, BackendMode.ANTHROPIC
        return other_mode if other - current >= self._balance_margin else self.mode

    def _burn_rate_target(self) -> BackendMode | None:
        """Pick the side that can serve longer relative to its windows' remaining time.

        For each window compute ``remaining / (time left until reset / window
        length)`` and adopt the smallest - the window that will run dry soonest
        relative to how long it still has to last. A reset time we do not know
        (Ollama without a session cookie) means assuming the window just started, i.e.
        the most generous reading, so an unknown never manufactures urgency.

        Anthropic gets a weight above 1.0 so that, at parity, we still favour
        spending the Claude subscription we are already paying for.

        各窓について「残量 ÷ (リセットまでの時間 ÷ 窓の全長)」を求め、最小値
        (相対的に最も早く枯渇する窓)を採用する。リセット時刻が不明な場合
        (セッションCookie未設定時のOllama)は「窓が始まったばかり」と仮定して最も甘く見積もる。
        不明であることを根拠に焦りを作らないためである。

        Anthropic側には1.0超の重みを掛ける。拮抗した場合でも、支払っている
        Claudeサブスクリプションの枠を優先して使うためである。
        """
        if self.ollama_snapshot is None or self.last_snapshot is None:
            return None
        anthropic = self._burn_rate(
            session=self._anthropic_window(anthropic_5h=True),
            session_reset=self.last_snapshot.reset_5h,
            weekly=self._anthropic_window(anthropic_5h=False),
            weekly_reset=self.last_snapshot.reset_7d,
        )
        # 実測のリセット時刻(設定ページ由来)だけを使う。推定値は表示専用であり、
        # 無い場合は「始まったばかり」扱いになる。
        # Only measured resets (from the settings page) count; estimates are
        # display-only, and a missing reset takes the generous reading.
        ollama_snap = self.ollama_snapshot
        ollama = self._burn_rate(
            session=None if ollama_snap.session_utilization is None else 1.0 - ollama_snap.session_utilization,
            session_reset=ollama_snap.session_reset,
            weekly=ollama_snap.weekly_remaining_ratio(),
            weekly_reset=ollama_snap.weekly_reset,
        )
        if anthropic is None or ollama is None:
            return None
        if not self._both_session_windows_comfortable():
            return None

        anthropic *= self._anthropic_weight
        # Ollamaへ移るときは重みだけで決める。戻るときはマージン分の差を求め、
        # 拮抗した状態での振動(切り替えのたびにプロンプトのキャッシュが無駄になる)を防ぐ。
        # The weight alone decides when to leave Anthropic. Coming back takes a
        # lead of the margin, so near-parity does not make the mode oscillate
        # (every switch throws the prompt cache away).
        if self.mode is BackendMode.ANTHROPIC:
            return BackendMode.FALLBACK if ollama > anthropic else self.mode
        lead = ollama * (1.0 + self._balance_margin)
        return BackendMode.ANTHROPIC if anthropic >= lead else self.mode

    def _burn_rate(
        self,
        *,
        session: float | None,
        session_reset: float | None,
        weekly: float | None,
        weekly_reset: float | None,
    ) -> float | None:
        """Smallest time-normalized remaining ratio across the two windows.

        各窓の時間正規化残量のうち最小のものを返す。
        """
        window_lengths = {"session": 5 * 3600, "weekly": 7 * 24 * 3600}
        rates: list[float] = []
        for remaining, reset, length in (
            (session, session_reset, window_lengths["session"]),
            (weekly, weekly_reset, window_lengths["weekly"]),
        ):
            if remaining is None:
                continue
            fraction_left = 1.0 if reset is None else max(0.0, reset - time.time()) / length
            # リセット済み(残時間0)でも「始まったばかり」と同じ扱いにする。
            # 次の観測で新しい値が入るため、ここで焦りを作る必要はない。
            # A window that has already reset reads as freshly started too; the
            # next observation will carry the new value, so no urgency here.
            rates.append(remaining / max(fraction_left, 1e-9))
        return min(rates) if rates else None

    def _both_session_windows_comfortable(self) -> bool:
        """True when both short windows hold at least the balance floor.

        短い窓が両方ともバランス開始の下限を満たす場合に True。
        """
        if self.ollama_snapshot is None or self.ollama_snapshot.session_utilization is None:
            return False
        if self.last_snapshot is None or self.last_snapshot.utilization_5h is None:
            return False
        ollama_session = 1.0 - self.ollama_snapshot.session_utilization
        anthropic_session = 1.0 - self.last_snapshot.utilization_5h
        return (
            anthropic_session >= self._balance_session_floor
            and ollama_session >= self._balance_session_floor
        )

    def _anthropic_window(self, *, anthropic_5h: bool) -> float | None:
        """Remaining ratio of one Anthropic window, or ``None`` when unknown.

        Anthropicの片方の窓の残量比率。不明なら ``None``。
        """
        if self.last_snapshot is None:
            return None
        utilization = (
            self.last_snapshot.utilization_5h if anthropic_5h else self.last_snapshot.utilization_7d
        )
        return None if utilization is None else 1.0 - utilization

    def _ensure(self, mode: BackendMode, reason: str) -> BackendMode:
        if mode is not self.mode:
            self._switch_to(mode, reason)
        else:
            self.last_reason = reason
        return self.mode

    def _switch_to(self, mode: BackendMode, reason: str) -> None:
        self.mode = mode
        self.last_reason = reason
        self.last_switch_at = time.time()
