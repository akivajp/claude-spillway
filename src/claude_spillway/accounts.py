"""Tell Claude accounts apart, and keep one quota tracker per account.

Several Claude accounts can send their traffic through the same proxy - a
personal subscription in one window and a team seat in another, say. Quota is a
property of the account, so mixing their readings into one tracker would make
every number on screen, and every failover decision, wrong for both.

The proxy still holds no credentials of its own. An account is recognised from
what its requests already carry, and nothing here is written to disk.

Claudeアカウントを見分け、アカウントごとにquotaトラッカーを1つずつ持つモジュール。
同じプロキシを複数のClaudeアカウントが通ることがある(あるウィンドウは個人の
サブスクリプション、別のウィンドウはチームの席、など)。quotaはアカウントに属する
ものなので、観測値を1つのトラッカーに混ぜると、表示される数値もフェイルオーバーの
判断も、どちらのアカウントにとっても誤りになる。

プロキシが自前の認証情報を持たない点は変わらない。アカウントはリクエストが元々
運んでいる情報から見分け、ここからディスクへは何も書き出さない。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .login import user_data_dir
from .quota import BackendMode, OllamaSnapshot, QuotaSnapshot, QuotaTracker

logger = logging.getLogger("claude_spillway.accounts")

#: File the accounts' last readings are kept in between runs.
#: 各アカウントの直近の観測値を、実行をまたいで残しておくファイル。
STATE_FILE_NAME = "accounts-state.json"

#: Readings older than this are not restored: by then every window has reset
#: several times over, and an account unused that long is better forgotten.
#: これより古い観測値は復元しない。その頃にはどの窓も何度もリセットされており、
#: それだけ使われていないアカウントは忘れてよい。
_STATE_MAX_AGE_SECONDS = 30 * 24 * 3600.0

#: Headers that carry the Anthropic credential, in the order they are looked at.
#: Anthropicの認証情報を運ぶヘッダー(参照する順)。
_CREDENTIAL_HEADER_NAMES = ("authorization", "x-api-key")

#: Response header naming the organization a request was billed to.
#: リクエストが計上された組織を示すレスポンスヘッダー。
ORGANIZATION_HEADER = "anthropic-organization-id"

#: Upper bound on tracked accounts. Far above any real use; it only keeps a
#: stream of throwaway credentials from growing the registry without limit.
#: 追跡するアカウント数の上限。実用上は十分すぎる値で、使い捨ての認証情報が
#: 流れ続けても台帳が際限なく膨らまないようにするためだけのもの。
MAX_ACCOUNTS = 8

#: Upper bound on remembered credential fingerprints (tokens rotate, so one
#: account accumulates several over time).
#: 記憶しておく認証情報の指紋の上限(トークンは更新されるため、1アカウントでも
#: 時間とともに複数たまる)。
_MAX_CREDENTIALS = 64

#: The older ``metadata.user_id`` format: ``user_<hash>_account_<uuid>_session_<uuid>``.
#: 旧形式の ``metadata.user_id``: ``user_<hash>_account_<uuid>_session_<uuid>``。
_LEGACY_USER_ID_RE = re.compile(r"_account_([0-9a-fA-F-]{8,})_session_")


def credential_fingerprint(headers: Mapping[str, str]) -> str | None:
    """Return a one-way fingerprint of the request's credential, or ``None``.

    The fingerprint - never the credential itself - is what the registry keys
    on, so a token is not kept anywhere it was not already being kept.

    リクエストの認証情報の一方向の指紋を返す。認証情報が無ければ ``None``。
    台帳のキーには認証情報そのものではなく指紋を使う。これにより、トークンの
    置き場所がこれまでより増えることはない。
    """
    for name in _CREDENTIAL_HEADER_NAMES:
        value = headers.get(name)
        if value:
            return hashlib.sha256(value.encode("utf-8")).hexdigest()
    return None


def state_path() -> Path:
    """Where the accounts' last readings are kept.

    各アカウントの直近の観測値の保存先。
    """
    return user_data_dir() / STATE_FILE_NAME


def load_state(path: Path | None = None) -> dict[str, Any]:
    """Read the saved state, or an empty one if there is none or it is unreadable.

    保存された状態を読む。無い場合や読めない場合は空の状態を返す。
    """
    try:
        data = json.loads((path or state_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(state: Mapping[str, Any], path: Path | None = None) -> None:
    """Write the state, replacing the file in one step. Failures are logged, not raised.

    Losing this file costs nothing but the numbers shown right after a restart,
    so it must never get in the way of relaying a request.

    状態を書き込む(ファイルは一度に置き換える)。失敗は例外にせずログに残す。
    このファイルを失っても、再起動直後に表示する数値が無くなるだけである。
    リクエストの中継を妨げてはならない。
    """
    target = path or state_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(temporary, target)
    except OSError as exc:
        logger.debug("could not save account readings to %s: %s", target, exc)


def _optional_text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _snapshot_from_state(raw: Any) -> QuotaSnapshot | None:
    """Rebuild a reading from its saved form, or ``None`` if it is not usable.

    Unknown keys are ignored and missing ones take their defaults, so a file
    written by another version still loads.

    保存された形から観測値を作り直す。使えない場合は ``None``。
    未知のキーは無視し、欠けているキーは既定値にするので、別のバージョンが書いた
    ファイルも読める。
    """
    if not isinstance(raw, Mapping) or not isinstance(raw.get("observed_at"), (int, float)):
        return None
    values: dict[str, Any] = {}
    for item in dataclasses.fields(QuotaSnapshot):
        value = raw.get(item.name)
        if item.name == "source":
            if isinstance(value, str):
                values[item.name] = value
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            values[item.name] = float(value)
        elif item.default is dataclasses.MISSING:
            # 既定値の無い欄(使用率など)は、欠けていれば None にする。
            # Fields without a default (the utilizations, ...) become None when absent.
            values[item.name] = None
    try:
        return QuotaSnapshot(**values)
    except TypeError:
        return None


def parse_account_uuid(body: bytes) -> str | None:
    """Read the account UUID Claude Code puts in a ``/v1/messages`` body.

    Claude Code sends ``metadata.user_id`` as a JSON string holding
    ``account_uuid`` (older versions: an underscore-joined string). Unlike the
    OAuth token, which is replaced every few hours, this stays the same for as
    long as the account is signed in, which is what makes it usable as an
    identity. Anything unreadable, or an empty value (API-key auth), is
    ``None``.

    Claude Codeが ``/v1/messages`` の本文に載せるアカウントUUIDを読む。
    Claude Codeは ``metadata.user_id`` に、``account_uuid`` を含むJSON文字列を
    入れて送る(古いバージョンはアンダースコア区切りの文字列)。数時間ごとに
    入れ替わるOAuthトークンと違い、サインインしている間は変わらないため、
    アカウントの識別に使える。読めない場合や空の場合(APIキー認証)は ``None``。
    """
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    metadata = data.get("metadata")
    user_id = metadata.get("user_id") if isinstance(metadata, dict) else None
    if not isinstance(user_id, str) or not user_id:
        return None
    try:
        # 現行形式: JSON文字列 / the current format: a JSON string
        fields = json.loads(user_id)
    except json.JSONDecodeError:
        # 旧形式: 区切り文字で連結された文字列 / the legacy joined string
        match = _LEGACY_USER_ID_RE.search(user_id)
        return match.group(1) if match else None
    if not isinstance(fields, dict):
        return None
    account_uuid = fields.get("account_uuid")
    return account_uuid if isinstance(account_uuid, str) and account_uuid else None


@dataclass
class _SavedAccount:
    """One account as read back from the state file.

    状態ファイルから読み戻した1アカウント分の記録。
    """

    account_uuid: str | None
    organization_id: str | None
    last_request_at: float | None
    snapshot: QuotaSnapshot


def _join_snapshots(one: QuotaSnapshot, two: QuotaSnapshot) -> QuotaSnapshot:
    """The newer of two readings of one account, with the newer Fable allowance.

    同じアカウントの2つの観測値のうち新しい方。Fableの枠は別の時刻に観測されるので、
    それも新しい方を採る。
    """
    older, newer = sorted((one, two), key=lambda snapshot: snapshot.observed_at)
    if (older.observed_at_7d_fable or 0.0) > (newer.observed_at_7d_fable or 0.0):
        return dataclasses.replace(
            newer,
            utilization_7d_fable=older.utilization_7d_fable,
            reset_7d_fable=older.reset_7d_fable,
            observed_at_7d_fable=older.observed_at_7d_fable,
        )
    return newer


def _join_saved(saved: list[_SavedAccount]) -> list[_SavedAccount]:
    """Join the entry without a UUID to the one that has it, per organization.

    Versions up to 0.11.1 kept two entries for one account when only some of
    its requests carried a UUID. Left alone if the organization has several
    UUIDs: nothing says which of them the entry belongs to.

    組織ごとに、UUIDの無い記録を、UUIDのある記録へまとめる。
    0.11.1 までは、UUIDを運ぶリクエストと運ばないリクエストが混ざると、1つの
    アカウントを2件として記録していた。組織内に複数のUUIDがある場合は、どれの
    ものか決められないので、そのままにする。
    """
    joined = list(saved)
    for blank in saved:
        if blank.account_uuid is not None or blank.organization_id is None:
            continue
        named = [
            item
            for item in joined
            if item.account_uuid is not None and item.organization_id == blank.organization_id
        ]
        if len(named) != 1:
            continue
        # 古い方の位置に置く(先頭のアカウントには特別な役割があるため)。
        # Keep the earlier position: the first account has a role of its own.
        blank_at, named_at = joined.index(blank), joined.index(named[0])
        times = [t for t in (blank.last_request_at, named[0].last_request_at) if t is not None]
        joined[min(blank_at, named_at)] = _SavedAccount(
            account_uuid=named[0].account_uuid,
            organization_id=blank.organization_id,
            last_request_at=max(times, default=None),
            snapshot=_join_snapshots(blank.snapshot, named[0].snapshot),
        )
        del joined[max(blank_at, named_at)]
    return joined


@dataclass
class Account:
    """One Claude account as seen by the proxy: its tracker and probe state.

    プロキシから見た1つのClaudeアカウント。トラッカーとプローブ用の状態を持つ。
    """

    tracker: QuotaTracker
    #: Stable identity from the request body, when the client sends one.
    #: リクエスト本文から得た安定した識別子(クライアントが送ってくる場合)。
    account_uuid: str | None = None
    #: Organization the account's requests are billed to, once a response has
    #: named it. One account UUID can belong to several organizations, each
    #: with a quota of its own.
    #: リクエストが計上される組織。レスポンスで判明してから入る。1つのアカウント
    #: UUIDが複数の組織に属することがあり、quotaは組織ごとに別である。
    organization_id: str | None = None
    #: Fingerprint of the credential most recently seen for this account.
    #: このアカウントで最後に見た認証情報の指紋。
    credential: str | None = None
    #: Auth headers stashed for the quota probe. In memory only.
    #: quota確認プローブ用に控えた認証ヘッダー。メモリ上にのみ保持する。
    captured_headers: dict[str, str] = field(default_factory=dict)
    #: Set once the usage endpoint answers this account in a way a retry will
    #: not change. Cleared when a different credential shows up.
    #: 使用量エンドポイントが、再試行しても変わらない形で失敗した場合に立てる。
    #: 別の認証情報が現れたら解除する。
    usage_unavailable: bool = False
    #: When a request from this account last passed through.
    #: このアカウントのリクエストが最後に通った時刻。
    last_request_at: float | None = None
    #: Position in the order in which accounts were last used; higher is more
    #: recent. Kept apart from the timestamp because a clock can tick too
    #: coarsely (about 15 ms on Windows) to order two requests in a row.
    #: アカウントが最後に使われた順番(大きいほど新しい)。時刻とは別に持つ。時計の
    #: 刻みが粗く(Windowsでは約15ミリ秒)、続けて届いた2つのリクエストの前後を
    #: 時刻では決められないことがあるため。
    recency: int = 0

    @property
    def identified(self) -> bool:
        """Whether any request has been attributed to this account yet.

        このアカウントに帰属するリクエストを、既に1件でも見たかどうか。
        """
        # 組織だけが分かっている場合もある(再起動後に観測値を復元したアカウント)。
        # An account can be known by its organization alone: one whose reading
        # was restored after a restart.
        return (
            self.credential is not None
            or self.account_uuid is not None
            or self.organization_id is not None
        )

    @property
    def id(self) -> str:
        """An identifier unique among the tracked accounts.

        追跡中のアカウントの中で一意な識別子。
        """
        if self.account_uuid:
            return (
                f"{self.account_uuid}:{self.organization_id}"
                if self.organization_id
                else self.account_uuid
            )
        if self.organization_id:
            # UUIDを運ばないクライアントでは、組織が最も安定した手がかりになる
            # (トークンが更新されても変わらない)。
            # For a client that sends no UUID the organization is the most
            # stable handle there is: it survives a refreshed token.
            return f"org:{self.organization_id}"
        if self.credential:
            # どちらも無い間(最初の応答が届くまで)は指紋の先頭で代用する。
            # With neither (until the first response) the fingerprint's head stands in.
            return f"key-{self.credential[:12]}"
        return "default"


def _recency(account: Account) -> tuple[int, float]:
    """Sort key for "used most recently": the order first, the timestamp second.

    An account restored from disk has no order yet in this run, so its saved
    timestamp decides among such accounts.

    「直近に使われた」順の並べ替えキー。順番を先に、時刻を次に見る。
    ディスクから復元したアカウントは、今回の実行ではまだ順番を持たないので、
    そうしたアカウント同士は保存されていた時刻で決まる。
    """
    return (account.recency, account.last_request_at or 0.0)


class AccountRegistry:
    """The accounts seen so far, with a tracker each and a shared view of Ollama.

    ``tracker_factory`` must build trackers that share one
    :class:`~claude_spillway.quota.OllamaState`; the Ollama-facing methods here
    rely on that to reach every account through any one tracker.

    The registry always holds at least one account. It starts with an
    unattributed one, which the first identified request claims, so a single
    account behaves exactly as it did before accounts were told apart.

    これまでに見たアカウントの台帳。アカウントごとのトラッカーと、共有のOllama状態を持つ。
    ``tracker_factory`` は、1つの :class:`~claude_spillway.quota.OllamaState` を
    共有するトラッカーを作ること。ここのOllama関連メソッドは、どれか1つの
    トラッカーを通じて全アカウントに届くことを前提にしている。

    台帳は常に1つ以上のアカウントを持つ。最初は帰属先の無いアカウントが1つあり、
    最初に識別できたリクエストがそれを引き取る。そのため、アカウントが1つだけの
    場合は、アカウントを区別する前とまったく同じ挙動になる。
    """

    def __init__(
        self, tracker_factory: Callable[[], QuotaTracker], max_accounts: int = MAX_ACCOUNTS
    ) -> None:
        self._tracker_factory = tracker_factory
        self._max_accounts = max(1, max_accounts)
        self._accounts: list[Account] = [Account(tracker=tracker_factory())]
        # 認証情報の指紋 → アカウント。挿入順を保つので、古いものから捨てられる。
        # Credential fingerprint -> account. Insertion-ordered, so the oldest go first.
        self._by_credential: dict[str, Account] = {}
        # 「直近に使われた順」を付けるための通し番号。
        # Running counter behind the most-recently-used order.
        self._sequence = 0

    # ------------------------------------------------------------------
    # 保存と復元 / saving and restoring
    # ------------------------------------------------------------------

    def export_state(self) -> dict[str, Any]:
        """Describe the accounts and their last readings for saving to disk.

        Identifiers and readings only. No credential, and nothing derived from
        one, is included.

        ディスクへ保存するための、アカウントと直近の観測値の記述を返す。
        含めるのは識別子と観測値だけで、認証情報も、認証情報から作ったものも含めない。
        """
        entries = []
        for account in self._accounts:
            snapshot = account.tracker.last_snapshot
            # 識別子が無いアカウントは、次回どの通信のものか照合できないので残さない。
            # Without an identifier there is nothing to match it by next time.
            if snapshot is None or not (account.account_uuid or account.organization_id):
                continue
            entries.append(
                {
                    "account_uuid": account.account_uuid,
                    "organization_id": account.organization_id,
                    "last_request_at": account.last_request_at,
                    "snapshot": dataclasses.asdict(snapshot),
                }
            )
        return {"version": 1, "accounts": entries}

    def restore_state(self, state: Mapping[str, Any], now: float | None = None) -> int:
        """Bring back the accounts saved by :meth:`export_state`. Returns how many.

        Meant to be called once, before any request. Windows whose reset time
        has passed while the proxy was down count as replenished. A restored
        account holds no credential: it is matched to live traffic again by its
        account UUID, or by the organization the first response names.

        :meth:`export_state` で保存したアカウントを復元する。復元した数を返す。
        リクエストを受ける前に一度だけ呼ぶ想定。プロキシが止まっている間にリセット
        時刻を過ぎた窓は、回復済みとして数える。復元したアカウントは認証情報を
        持たない。実際の通信とは、アカウントUUID、または最初の応答が名指しする
        組織によって、改めて対応付けられる。
        """
        now = time.time() if now is None else now
        saved: list[_SavedAccount] = []
        entries = state.get("accounts") if isinstance(state, Mapping) else None
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, Mapping):
                continue
            snapshot = _snapshot_from_state(entry.get("snapshot"))
            account_uuid = _optional_text(entry.get("account_uuid"))
            organization_id = _optional_text(entry.get("organization_id"))
            if snapshot is None or not (account_uuid or organization_id):
                continue
            if now - snapshot.observed_at > _STATE_MAX_AGE_SECONDS:
                continue
            last_request_at = entry.get("last_request_at")
            saved.append(
                _SavedAccount(
                    account_uuid=account_uuid,
                    organization_id=organization_id,
                    last_request_at=(
                        float(last_request_at)
                        if isinstance(last_request_at, (int, float))
                        else None
                    ),
                    snapshot=snapshot,
                )
            )
        restored: list[Account] = []
        for item in _join_saved(saved):
            account = Account(
                tracker=self._tracker_factory(),
                account_uuid=item.account_uuid,
                organization_id=item.organization_id,
                last_request_at=item.last_request_at,
            )
            account.tracker.observe(item.snapshot.rolled_over(now))
            restored.append(account)
        if restored:
            # 起動時からある帰属先の無いアカウントと入れ替える。
            # They take the place of the unattributed account from startup.
            self._accounts = restored[: self._max_accounts]
        return len(restored)

    # ------------------------------------------------------------------
    # 参照 / lookups
    # ------------------------------------------------------------------

    @property
    def accounts(self) -> list[Account]:
        """Every tracked account, oldest first.

        追跡中の全アカウント(古い順)。
        """
        return list(self._accounts)

    @property
    def primary(self) -> Account:
        """The longest-standing account; where credential-less requests land.

        最も古くからあるアカウント。認証情報の無いリクエストの帰属先でもある。
        """
        return self._accounts[0]

    @property
    def current(self) -> Account:
        """The account that most recently sent a request.

        最後にリクエストを送ってきたアカウント。
        """
        return max(self._accounts, key=_recency)

    def label(self, account: Account) -> str:
        """A short name for display: enough to tell the accounts apart.

        表示用の短い名前。アカウント同士を見分けられる程度の長さにする。
        """
        if account.account_uuid:
            head = account.account_uuid[:8]
            shared = sum(1 for other in self._accounts if other.account_uuid == account.account_uuid)
            if shared > 1:
                # 同じUUIDが複数の組織にある場合は、組織の先頭も添えて区別する。
                # The same UUID in several organizations: add the organization's head.
                return f"{head}/{(account.organization_id or '?')[:8]}"
            return head
        if account.organization_id:
            return f"org-{account.organization_id[:8]}"
        if account.credential:
            return f"key-{account.credential[:8]}"
        return "-"

    # ------------------------------------------------------------------
    # アカウントの特定 / attributing requests
    # ------------------------------------------------------------------

    def resolve(
        self,
        headers: Mapping[str, str],
        account_uuid: Callable[[], str | None] | None = None,
        *,
        create: bool = True,
    ) -> Account | None:
        """Return the account a request belongs to.

        A credential seen before is answered from memory. A new one is matched
        by ``account_uuid`` (called only then, since it parses the body), which
        is how a refreshed token stays with its account; failing that, a new
        account is started - unless ``create`` is false, in which case ``None``
        says "not known yet". Requests with no credential at all go to
        :attr:`primary`.

        Matching a new credential by UUID is a guess when that UUID exists in
        more than one organization; :meth:`confirm` corrects it from the
        response. Until then the guess only affects which account's mode the
        request is routed by.

        リクエストが属するアカウントを返す。
        既に見た認証情報は記憶から答える。新しい認証情報は ``account_uuid``
        (本文の解析を伴うため、このときだけ呼ぶ)で照合する。更新されたトークンが
        同じアカウントに紐づき続けるのはこの照合による。照合できなければ新しい
        アカウントを作る。ただし ``create`` が偽なら作らず、``None``
        (まだ分からない)を返す。認証情報がまったく無いリクエストは
        :attr:`primary` に帰属させる。

        同じUUIDが複数の組織にある場合、UUIDによる照合は推測になる。
        :meth:`confirm` がレスポンスを見て訂正する。それまでの間、推測が影響
        するのは「どのアカウントのモードで経路を決めるか」だけである。
        """
        fingerprint = credential_fingerprint(headers)
        if fingerprint is None:
            account = self.primary
        else:
            account = self._by_credential.get(fingerprint)
            if account is None:
                uuid = account_uuid() if account_uuid is not None else None
                account = self._match_by_uuid(uuid)
                if account is None:
                    if not create:
                        return None
                    account = self._claim_or_create(uuid)
                self._bind(fingerprint, account)
        self._touch(account)
        return account

    def confirm(
        self, account: Account, headers: Mapping[str, str], organization_id: str | None
    ) -> Account:
        """Settle which account a request belonged to, now that Anthropic answered.

        The response names the organization. Usually that only fills in a
        blank; but if it differs from the account :meth:`resolve` guessed, the
        credential belongs to the same person in another organization, and it
        is re-bound to an account of its own. It also rescues clients that send
        no account UUID: their refreshed token first looks like a new account,
        and the organization shows it to be a known one. Callers should use the
        returned account for everything they record about the response.

        Anthropicの応答を受けて、リクエストがどのアカウントのものだったかを確定する。
        レスポンスは組織を名指しする。通常は空欄を埋めるだけだが、:meth:`resolve`
        が推測したアカウントの組織と異なる場合、その認証情報は同じ人の別組織の
        ものなので、専用のアカウントへ紐づけ直す。アカウントUUIDを送らない
        クライアントもここで救う。更新されたトークンは最初は新しいアカウントに
        見えるが、組織が一致すれば既知のアカウントだと分かる。呼び出し側は、
        レスポンスに関する記録にはここで返されたアカウントを使うこと。
        """
        if not organization_id or account.organization_id == organization_id:
            return account
        other = self._known_in(organization_id, account)
        if other is None:
            if account.organization_id is None:
                # 初めて組織が分かった。空欄を埋めるだけでよい。
                # The organization is known for the first time: fill in the blank.
                account.organization_id = organization_id
                return account
            # 推測が外れていた: 同じUUIDだが組織が違う。専用のアカウントを作る。
            # The guess was wrong: same UUID, another organization. Start its own.
            other = self._create(account.account_uuid)
            other.organization_id = organization_id
        elif account.organization_id is None and len(self._accounts) > 1:
            # この認証情報のために仮に作ったアカウントは、既存のアカウントの
            # ものだった(UUIDを運ばないクライアントのトークンが更新された場合)。
            # 二重に数えないよう、仮のアカウントを捨てる。
            # The account started for this credential turns out to be one that
            # was already known - a refreshed token from a client that sends no
            # UUID. Drop the provisional one so it is not counted twice.
            # 同じ認証情報の並行リクエストが先に捨てていることがあるため、remove は使わない。
            # A concurrent request with the same credential may have dropped it
            # already, so this must not be a remove() that insists on finding it.
            self._accounts = [candidate for candidate in self._accounts if candidate is not account]
            self._by_credential = {
                key: value for key, value in self._by_credential.items() if value is not account
            }
        if other.account_uuid is None:
            # UUID無しで知っていたアカウントのUUIDが分かった。
            # The UUID of an account known without one has turned up.
            other.account_uuid = account.account_uuid
        fingerprint = credential_fingerprint(headers)
        if fingerprint is not None:
            self._bind(fingerprint, other)
        self._touch(other)
        return other

    def _known_in(self, organization_id: str, account: Account) -> Account | None:
        """Find ``account`` among the accounts already known in an organization.

        The same UUID (or none on both sides) is a match. One account can also
        be seen both ways: Claude Code sends the UUID only when its config
        records a sign-in, so a token shared through the environment comes
        without one until somebody signs in. So a missing UUID matches too, as
        long as the organization has only one candidate.

        ``account`` と同じものを、その組織で既に知っているアカウントから探す。
        UUIDが同じ(または双方とも無い)なら一致とする。1つのアカウントが両方の形で
        現れることもある。Claude CodeがUUIDを送るのは、設定にサインインの記録が
        あるときだけなので、環境変数で共有したトークンには、誰かがサインインするまで
        UUIDが付かない。そのため、片方にUUIDが無い場合も、その組織の候補が1つだけなら
        一致とみなす。
        """
        known = [
            candidate
            for candidate in self._accounts
            if candidate is not account and candidate.organization_id == organization_id
        ]
        for candidate in known:
            if candidate.account_uuid == account.account_uuid:
                return candidate
        if len(known) == 1 and (account.account_uuid is None or known[0].account_uuid is None):
            return known[0]
        return None

    def _touch(self, account: Account) -> None:
        """Mark ``account`` as the one used most recently.

        ``account`` を、直近に使われたアカウントとして記録する。
        """
        self._sequence += 1
        account.recency = self._sequence
        account.last_request_at = time.time()

    def _match_by_uuid(self, uuid: str | None) -> Account | None:
        if not uuid:
            return None
        matches = [account for account in self._accounts if account.account_uuid == uuid]
        if not matches:
            return None
        # 複数ある(同じUUIDが複数組織にある)場合は、直近に使われた方を仮に選ぶ。
        # Several (one UUID across organizations): take the most recent as a guess.
        return max(matches, key=_recency)

    def _claim_or_create(self, uuid: str | None) -> Account:
        first = self._accounts[0]
        if not first.identified:
            # 起動時からある帰属先の無いアカウントを引き取る。
            # Claim the unattributed account that has been there since startup.
            first.account_uuid = uuid
            return first
        return self._create(uuid)

    def _create(self, uuid: str | None) -> Account:
        account = Account(tracker=self._tracker_factory(), account_uuid=uuid)
        self._accounts.append(account)
        if len(self._accounts) > self._max_accounts:
            # 上限を超えたら、最も長く使われていないものを捨てる(今作ったものは除く)。
            # Over the cap: drop the least recently used, never the one just made.
            stale = min(self._accounts[:-1], key=_recency)
            self._accounts.remove(stale)
            self._by_credential = {
                key: value for key, value in self._by_credential.items() if value is not stale
            }
        return account

    def _bind(self, fingerprint: str, account: Account) -> None:
        # 入れ直して挿入順の末尾へ移す(最近使ったものを残すため)。
        # Re-insert so it moves to the end of the insertion order.
        self._by_credential.pop(fingerprint, None)
        self._by_credential[fingerprint] = account
        account.credential = fingerprint
        while len(self._by_credential) > _MAX_CREDENTIALS:
            del self._by_credential[next(iter(self._by_credential))]

    # ------------------------------------------------------------------
    # Ollama側(全アカウント共通) / the Ollama side, common to all accounts
    # ------------------------------------------------------------------

    @property
    def ollama_snapshot(self) -> OllamaSnapshot | None:
        """The latest Ollama reading.

        直近のOllamaの観測値。
        """
        return self.primary.tracker.ollama_snapshot

    @property
    def ollama_unavailable_reason(self) -> str | None:
        """Why Ollama cannot be used at all, or ``None`` while it can.

        Ollamaがそもそも使えない理由。使える間は ``None``。
        """
        return self.primary.tracker.ollama_unavailable_reason

    def observe_ollama(self, snapshot: OllamaSnapshot) -> None:
        """Take in a new Ollama reading and let every account re-decide.

        新しいOllamaの観測値を取り込み、全アカウントに再判定させる。
        """
        self.primary.tracker.observe_ollama(snapshot)
        self._reevaluate_others(self.primary)

    def roll_over_ollama(self, now: float | None = None) -> None:
        """Count Ollama's windows past their reset as replenished.

        Readings stop when the ollama.com session expires. Without this, one
        taken while Ollama was exhausted would rule it out until a restart.

        リセット時刻を過ぎたOllamaの窓を、回復済みとして数える。
        ollama.comのセッションが失効すると観測が止まる。これが無いと、枯渇中に
        取った観測値のせいで、再起動するまでOllamaを使えないままになる。
        """
        snapshot = self.ollama_snapshot
        if snapshot is None:
            return
        rolled = snapshot.rolled_over(now)
        if rolled is not snapshot:
            self.observe_ollama(rolled)

    def mark_ollama_unavailable(
        self, reason: str, retry_after_seconds: float | None = None
    ) -> None:
        """Record that Ollama cannot serve at all; every account goes back to Anthropic.

        Ollamaがそもそも使えないことを記録する。全アカウントがAnthropicへ戻る。
        """
        self.primary.tracker.mark_ollama_unavailable(reason, retry_after_seconds)
        self._reevaluate_others(self.primary)

    def note_ollama_failures(self, consecutive_failures: int, account: Account) -> BackendMode:
        """Tell every account Ollama keeps failing; return ``account``'s mode.

        Whether to leave Ollama depends on each account's own Anthropic
        headroom, so each tracker is asked rather than one deciding for all.

        Ollamaが失敗し続けていることを全アカウントに伝え、``account`` のモードを返す。
        Ollamaから離れるかどうかは各アカウントのAnthropic残量によるため、1つの
        トラッカーに決めさせず、それぞれに判断させる。
        """
        for other in self._accounts:
            other.tracker.note_ollama_failures(consecutive_failures)
        return account.tracker.mode

    def _reevaluate_others(self, done: Account) -> None:
        for account in self._accounts:
            if account is not done:
                account.tracker.reevaluate()
