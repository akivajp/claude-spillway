"""``claude-spillway monitor``: TUI that shows the state of a running proxy.

``claude-spillway monitor``: 稼働中プロキシの状態を表示するTUI。
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime

import httpx
from rich.console import Console, Group
from rich.live import Live
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from .i18n import t
from .quota import OLLAMA_UNAVAILABLE_REASONS


def _remaining(utilization: float | None) -> float | None:
    # The status endpoint reports utilization (used ratio); the TUI shows the
    # remaining ratio, so invert it here.
    # ステータスAPIは使用率を返すが、TUIでは残量を表示するためここで反転する。
    if utilization is None:
        return None
    return 1.0 - utilization


def _fmt_pct(ratio: float | None) -> str:
    if ratio is None:
        return "-"
    pct = ratio * 100
    color = "green" if pct >= 30 else ("yellow" if pct >= 10 else "red")
    return f"[{color}]{pct:5.1f}%[/{color}]"


def _fmt_time(ts: float | None) -> str:
    # Timestamps come over the wire as UTC epoch seconds; show them in the
    # viewer's local time zone.
    # タイムスタンプはUTCのエポック秒で受け取るため、表示は実行環境のローカル時刻に直す。
    if ts is None:
        return "-"
    moment = datetime.fromtimestamp(ts, tz=UTC).astimezone()
    # 半日以上前の時刻には日付も付ける。再起動後に復元した観測値は前日以前のものかも
    # しれず、時刻だけでは今日の値に見えてしまうため。
    # A time more than half a day old gets its date too: a reading restored
    # after a restart may be from an earlier day, and the time alone would pass
    # for today's.
    if time.time() - ts > 12 * 3600:
        return moment.strftime("%m-%d %H:%M")
    return moment.strftime("%H:%M:%S")


def _fmt_reset(ts: float | None) -> str:
    """Render a reset time as a local clock time plus how long until then.

    The absolute time answers "when can I use it again"; the countdown answers
    "how long do I have to wait", and both are wanted at a glance.

    リセット時刻を「ローカル時刻 + あとどれくらいか」の形で表示する。
    絶対時刻は「いつ使えるようになるか」、カウントダウンは「あとどれだけ待つか」に
    答えるもので、一目で両方を知りたいため併記する。
    """
    if ts is None:
        return "-"
    remaining = int(ts - datetime.now(tz=UTC).timestamp())
    # 半日より先(週次窓など)は、今日か明日のことに読めないよう日付も付ける。
    # More than half a day ahead (a weekly window), the date goes with it, so
    # that it does not read as today or tomorrow.
    form = "%m-%d %H:%M" if remaining > 12 * 3600 else "%H:%M"
    clock = datetime.fromtimestamp(ts, tz=UTC).astimezone().strftime(form)
    if remaining <= 0:
        # 既に過ぎている(次のリクエストで新しい値が入る)。
        # Already past; the next reading will carry a fresh value.
        return clock
    hours, minutes = divmod(remaining // 60, 60)
    if hours >= 24:
        delta = t("monitor.reset.days", d=hours // 24, h=hours % 24)
    elif hours:
        delta = t("monitor.reset.hours", h=hours, m=f"{minutes:02d}")
    else:
        delta = t("monitor.reset.minutes", m=minutes)
    return f"{clock} ({t('monitor.reset.in', delta=delta)})"


def _fmt_estimated_reset(ts: float | None) -> str:
    """Render an estimated reset with a tilde, marking it as never a measurement.

    Anthropic's resets are reported by Anthropic; Ollama's are inferred. The
    prefix is the only honest way to show both in one table.

    予測リセット時刻を波ダッシュ付きで表示する。Anthropicの値は実測、Ollamaの値は
    推論である。同じ表に両方を出す以上、接頭辞で区別するのが誠実な表示方法。
    """
    if ts is None:
        # 利用率の上昇がまだ観測されていない(= 予測の材料が無い)。
        # No rise observed yet, so there is nothing to estimate from.
        return "-"
    return f"~{_fmt_reset(ts)}"


def _fmt_session_expiry(ts: float) -> str:
    """Render the ollama.com session expiry as a date plus days left.

    Amber under 14 days, red once past - the cue to run ``ollama-login`` again.

    ollama.comセッションの有効期限を「日付 (あとN日)」で表示する。
    残り14日未満で黄色、過ぎたら赤にし、``ollama-login`` の再実行を促す。
    """
    date = datetime.fromtimestamp(ts, tz=UTC).astimezone().strftime("%Y-%m-%d")
    days = int((ts - time.time()) // 86400)
    if days < 0:
        return f"[red]{t('monitor.session.expired', date=date)}[/red]"
    text = t("monitor.session.days_left", date=date, days=days)
    return f"[yellow]{text}[/yellow]" if days < 14 else text


def _fmt_mode(mode: str) -> str:
    """Render a backend mode with its colour.

    バックエンドのモードを色付きで表示する。
    """
    return {
        "anthropic": "[bold green]ANTHROPIC[/bold green]",
        "fallback": "[bold yellow]OLLAMA (fallback)[/bold yellow]",
    }.get(mode, mode)


def _quota_table(anthropic: dict, title: str) -> Table:
    """Build the Anthropic quota table for one account.

    1アカウントぶんのAnthropic quotaの表を作る。
    """
    table = Table(title=title, show_lines=False)
    table.add_column(t("monitor.col.metric"))
    table.add_column(t("monitor.col.remaining"), justify="right")
    table.add_column(t("monitor.col.resets_at"), justify="right")
    table.add_column(t("monitor.col.observed_at"), justify="right")
    table.add_row(
        t("monitor.row.window_5h"),
        _fmt_pct(_remaining(anthropic.get("utilization_5h"))),
        _fmt_reset(anthropic.get("reset_5h")),
        _fmt_time(anthropic.get("observed_at")),
    )
    table.add_row(
        t("monitor.row.window_7d"),
        _fmt_pct(_remaining(anthropic.get("utilization_7d"))),
        _fmt_reset(anthropic.get("reset_7d")),
        _fmt_time(anthropic.get("observed_at")),
    )
    if anthropic.get("utilization_7d_fable") is not None:
        # Fableだけの週次枠。Fableへのリクエストの応答でしか更新されないので、
        # 観測時刻は他の行と別に、この値自身のものを出す。
        # The Fable-only weekly allowance. Only responses to Fable requests
        # refresh it, so its observation time is its own, not the row above's.
        table.add_row(
            t("monitor.row.window_7d_fable"),
            _fmt_pct(_remaining(anthropic.get("utilization_7d_fable"))),
            _fmt_reset(anthropic.get("reset_7d_fable")),
            _fmt_time(anthropic.get("observed_at_7d_fable")),
        )
    if anthropic.get("requests_remaining_ratio") is not None:
        table.add_row(
            t("monitor.row.requests"),
            _fmt_pct(anthropic.get("requests_remaining_ratio")),
            "",
            _fmt_time(anthropic.get("observed_at")),
        )
    if anthropic.get("tokens_remaining_ratio") is not None:
        table.add_row(
            t("monitor.row.tokens"),
            _fmt_pct(anthropic.get("tokens_remaining_ratio")),
            "",
            _fmt_time(anthropic.get("observed_at")),
        )
    table.add_row(t("monitor.row.min_remaining"), _fmt_pct(anthropic.get("remaining_ratio")), "", "")
    return table


def _build_renderable(data: dict, url: str, dashboard_url: str, error: str | None) -> Group:
    # 複数のClaudeアカウントが通っている場合の内訳。古いサーバーはこの項目を
    # 返さないため、2つ以上あるときだけアカウント別の表示に切り替える。
    # The per-account breakdown when several Claude accounts use the proxy.
    # Older servers do not send it, so the per-account layout only kicks in
    # when there are two or more.
    accounts = data.get("accounts") or []
    multi = len(accounts) > 1
    if multi:
        # アカウントごとにモードが違いうるので、1行ずつ並べる。
        # Modes can differ per account, so each gets a line of its own.
        mode_label = "".join(
            f"\n  {account.get('label', '?')}: {_fmt_mode(account.get('mode', 'unknown'))}"
            for account in accounts
        )
    else:
        mode_label = _fmt_mode(data.get("mode", "unknown"))

    # 観測値の取得元。使用量エンドポイント経由ならquotaを消費していないことが分かる。
    # Where the reading came from: the usage endpoint means no quota was spent on it.
    source = (data.get("anthropic") or {}).get("source")
    source_line = f"\nsource   : {t('monitor.source.' + source)}" if source else ""

    # updated は現在時刻ではなく最新の観測時刻を表示する。現在時刻にすると
    # 毎フレーム再描画の誘因になり、ちらつきを生むため。
    # Show the freshest observation, not the wall clock: a running clock would
    # force a redraw every frame and flicker with it.
    observed = max(
        (v for v in (anthropic.get("observed_at"), ollama.get("observed_at")) if v), default=None
    ) if (anthropic := data.get("anthropic", {}), ollama := data.get("ollama", {})) else None
    updated = _fmt_time(observed) if observed else datetime.now(tz=UTC).astimezone().strftime("%H:%M:%S")
    # ダッシュボードのURLはここにしか出さない。monitor を開いている時点で
    # 状態を見たい意図は明らかであり、専用のサブコマンドを別に覚えるより、
    # 目の前に出ている方が見つかる。rich のリンク記法により、対応端末では
    # そのままクリックで開ける。
    # The dashboard URL is surfaced only here: someone running monitor already
    # wants to see the state, so the address belongs in front of them rather
    # than behind a separate subcommand to remember. Rich's link markup makes
    # it clickable on terminals that support it.
    header = Panel(
        f"backend  : {mode_label}\n"
        f"endpoint : {url}\n"
        f"dashboard: [link={dashboard_url}]{dashboard_url}[/link]\n"
        f"updated  : {updated}"
        f"{source_line}",
        title="claude-spillway monitor",
        border_style="cyan",
    )

    if error is not None:
        return Group(
            header,
            Panel(f"[red]{escape(error)}[/red]", title=t("monitor.error.title"), border_style="red"),
        )

    anthropic = data.get("anthropic", {})
    ollama = data.get("ollama", {})

    if anthropic.get("observed_at") is None and ollama.get("last_request_at") is None:
        # This proxy holds no Anthropic credentials of its own: it can only
        # read quota from the response headers of real requests Claude Code
        # sends through it. Say so explicitly while nothing has passed yet.
        # このプロキシはAnthropicの認証情報を保持せず、Claude Codeからの実リクエストを
        # 中継して初めてレスポンスヘッダーからquotaを観測できる設計のため、
        # 一度もリクエストが通っていない間は数値が出せない。その旨を明示する。
        return Group(
            header,
            Panel(
                t("monitor.waiting.body"),
                title=t("monitor.waiting.title"),
                border_style="yellow",
            ),
        )
    thresholds = data.get("thresholds", {})

    # Anthropicの表。複数アカウントのときは、アカウント名を題に添えて1つずつ並べる。
    # The Anthropic table(s): with several accounts, one each, named in the title.
    if multi:
        tables = [
            _quota_table(
                account.get("anthropic") or {},
                f"{t('monitor.quota.title')} · {account.get('label', '?')}",
            )
            for account in accounts
        ]
    else:
        tables = [_quota_table(anthropic, t("monitor.quota.title"))]

    ollama_table = Table(title=t("monitor.ollama.title"), show_lines=False)
    ollama_table.add_column(t("monitor.col.item"))
    ollama_table.add_column(t("monitor.col.value"), justify="right")
    ollama_table.add_column(t("monitor.col.resets_at"), justify="right")
    ollama_table.add_column(t("monitor.col.observed_at"), justify="right")
    problem = ollama.get("usage_problem")
    if problem:
        # 使用率を読めない理由(Cookie失効など)を最上段に示す。
        # Say up front why utilization cannot be read (stale cookie, ...).
        ollama_table.add_row(
            t("monitor.row.usage_problem"), f"[red]{t('monitor.ollama.problem.' + problem)}[/red]", "", ""
        )
    # 設定ページから読んだ実測のリセット時刻があればそれを出す。無ければ、
    # 利用率の上昇から求めた「上限値」を波ダッシュ付きで示す(確定値ではないため)。
    # Show the measured reset from the settings page when there is one;
    # otherwise the estimated upper bound with a tilde marking it as such.
    ollama_table.add_row(
        t("monitor.row.session_window"),
        _fmt_pct(_remaining(ollama.get("session_utilization"))),
        _fmt_reset(ollama["session_reset"])
        if ollama.get("session_reset")
        else _fmt_estimated_reset(ollama.get("estimated_session_reset")),
        _fmt_time(ollama.get("observed_at")),
    )
    ollama_table.add_row(
        t("monitor.row.weekly_window"),
        _fmt_pct(_remaining(ollama.get("weekly_utilization"))),
        _fmt_reset(ollama["weekly_reset"])
        if ollama.get("weekly_reset")
        else _fmt_estimated_reset(ollama.get("estimated_weekly_reset")),
        _fmt_time(ollama.get("observed_at")),
    )
    top_models = ollama.get("weekly_models") or []
    if top_models:
        summary = ", ".join(f"{m['name']} ({m['request_count']})" for m in top_models[:3])
        ollama_table.add_row(t("monitor.row.top_models"), summary, "")
    # ここから下はこのプロキシが中継した分のみの自己計測値。
    # Below this point: self-measured counters covering only what this proxy relayed.
    ollama_table.add_row(t("monitor.row.relayed"), str(ollama.get("requests_sent", 0)), "", "")
    ollama_table.add_row(t("monitor.row.failed"), str(ollama.get("requests_failed", 0)), "", "")
    failures = ollama.get("consecutive_failures") or 0
    if failures:
        ollama_table.add_row(
            t("monitor.row.consecutive_failures"), f"[red]{failures}[/red]", "", ""
        )
    ollama_table.add_row(
        t("monitor.row.last_status"), str(ollama.get("last_status_code") or "-"), "", ""
    )
    ollama_table.add_row(
        t("monitor.row.last_request_at"), _fmt_time(ollama.get("last_request_at")), "", ""
    )
    if ollama.get("session_expires"):
        ollama_table.add_row(
            t("monitor.row.session_expires"), _fmt_session_expiry(ollama["session_expires"]), "", ""
        )
    if ollama.get("last_error"):
        ollama_table.add_row(t("monitor.row.last_error"), f"[red]{ollama['last_error']}[/red]", "", "")

    # Ollamaをフェイルオーバー先として使えるか。古いサーバーはこの項目を返さない
    # ため、False と明示された場合だけ「使えない」とみなす。
    # Whether Ollama can serve as the failover target. Older servers do not send
    # the field, so only an explicit False counts as "cannot".
    if ollama.get("available") is False:
        # 使えない間(未設定・利用枠なし・402)はOllamaの表ごと出さない。閾値と
        # ポリシーも働かないため、代わりにフォールバック停止中である旨と理由を示す。
        # While unusable (not configured, no allowance, 402) the Ollama table is
        # left out altogether. The thresholds and policy do not apply either, so
        # say that failover is off, and why, in their place.
        reason = ollama.get("unavailable_reason") or "?"
        key = "monitor.ollama.unavailable." + reason
        why = t(key) if reason in OLLAMA_UNAVAILABLE_REASONS else reason
        footer = Panel(t("monitor.footer.fallback_off", reason=why), border_style="dim")
        return Group(header, *tables, footer)

    footer = Panel(
        t(
            "monitor.footer.thresholds",
            fallback=thresholds.get("fallback_pct", "?"),
            recovery=thresholds.get("recovery_pct", "?"),
        )
        + "\n"
        + t(
            "monitor.footer.policy",
            policy=data.get("policy", "?"),
            reason=data.get("reason", "?"),
        ),
        border_style="dim",
    )

    return Group(header, *tables, ollama_table, footer)


def _describe_error(url: str, exc: httpx.HTTPError) -> str:
    """Say why the status could not be read, in the proxy's own words when it refused.

    A 403 from the proxy names the setting to change; httpx only gives the code.

    状態を取得できなかった理由。プロキシに断られたときは、プロキシの説明を示す。
    プロキシの403には変えるべき設定が書いてあるが、httpxの例外には状態コードしか無い。
    """
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 403:
        try:
            return t("monitor.error.refused", url=url, message=exc.response.json()["error"]["message"])
        except (ValueError, KeyError, TypeError):
            # このプロキシの応答ではない / not a reply of this proxy
            pass
    return t("monitor.error.body", url=url, error=exc)


def run_monitor(host: str, port: int, interval: float) -> None:
    """Poll a running claude-spillway on the given host/port and render its state.

    Redrawing is the only thing a TUI can do badly: doing it faster than the
    data changes makes the panel flicker without telling the user anything, so
    the automatic refresh is disabled and a frame is rendered only when the
    status payload actually differs from the previous one.

    指定ホスト・ポートで稼働中のclaude-spillwayの状態を定期ポーリングして表示する。
    TUIで失败しやすいのは再描画の方である。データが変化していないのに高頻度で
    再描画すると、何の情報も増やさずに画面がちらつく。そのため自動再描画を無効化し、
    statusの内容が前回と異なるときだけフレームを描き直す。
    """
    url = f"http://{host}:{port}/_spillway/status"
    # 同じプロキシが配信するブラウザ用ダッシュボード。表示のみで、取得はしない。
    # The browser dashboard the same proxy serves; shown, never fetched.
    dashboard_url = f"http://{host}:{port}/_spillway/"
    console = Console()
    client = httpx.Client(timeout=5.0)
    # 直近フレームの指紋。statusのJSONとエラー文言が同一なら再描画しない。
    # Fingerprint of the last rendered frame: same payload and error, no redraw.
    last_frame: tuple[str, str | None] | None = None

    try:
        # auto_refresh=False: 自前の4Hz再描画がちらつきの原因だった。
        # auto_refresh=False: its own 4 Hz redraw was the flicker.
        with Live(console=console, auto_refresh=False, screen=False) as live:
            while True:
                error: str | None = None
                data: dict = {}
                try:
                    resp = client.get(url)
                    resp.raise_for_status()
                    data = resp.json()
                except httpx.HTTPError as exc:
                    error = _describe_error(url, exc)
                # uptime_seconds は取得のたびに増えるため指紋から除外する。
                # これが含まれると毎回「変化あり」扱いになり、比較が無意味になる。
                # uptime_seconds grows on every poll, so it is excluded from the
                # fingerprint: kept in, every poll would count as a change.
                if isinstance(data.get("uptime_seconds"), (int, float)):
                    stable = {k: v for k, v in data.items() if k != "uptime_seconds"}
                else:
                    stable = data
                frame = (json.dumps(stable, sort_keys=True), error)
                if frame != last_frame:
                    last_frame = frame
                    live.update(_build_renderable(data, url, dashboard_url, error), refresh=True)
                time.sleep(interval)
    except KeyboardInterrupt:
        pass
    finally:
        client.close()
