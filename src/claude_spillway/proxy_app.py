"""FastAPI app that Claude Code points ``ANTHROPIC_BASE_URL`` at.

Claude Codeから見て ``ANTHROPIC_BASE_URL`` の向き先となるFastAPIアプリ。
"""

from __future__ import annotations

import fnmatch
import ipaddress
import json
import logging
import time
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from importlib import resources
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from .accounts import (
    ORGANIZATION_HEADER,
    Account,
    AccountRegistry,
    load_state,
    parse_account_uuid,
    save_state,
)
from .backends import ClientGoneError, ProxyBackends, to_streaming_response
from .config import Settings
from .i18n import get_language, negotiate_language, set_language, supported_languages, t
from .models import DirectModelRegistry
from .networks import AllowedNetworks, NetworkFilterMiddleware
from .profiles import AccountsConfigWatcher, profile_names_by_account
from .quota import (
    OLLAMA_PAYMENT_RETRY_SECONDS,
    BackendMode,
    OllamaState,
    QuotaTracker,
    RoutingPolicy,
)
from .recovery import RecoveryProbe

logger = logging.getLogger("claude_spillway.proxy")

#: The one and only endpoint subject to failover. count_tokens, model listing
#: and friends always go to Anthropic because Ollama's compatibility shim is
#: unstable for them (ollama/ollama#13949).
#:
#: フェイルオーバーの対象とする唯一のエンドポイント。
#: count_tokens やモデル一覧取得等はOllamaの互換シムが不安定なため
#: (ollama/ollama#13949) 常にAnthropicへ流す。
_FAILOVER_PATH = "v1/messages"

#: Token counting, which Claude Code calls with whatever model is selected.
#: It always goes to Anthropic; when the selected model is one Anthropic has
#: never heard of, the model field is swapped for a stand-in first.
#:
#: トークン数の見積もり。Claude Codeは選択中のモデル名でこれを呼ぶ。
#: 常にAnthropicへ送る。選択中のモデルをAnthropicが知らない場合の扱いは
#: :func:`_direct_count_tokens_body` を参照。
_COUNT_TOKENS_PATH = "v1/messages/count_tokens"

#: Endings of names nobody can first serve a page from and then aim at another
#: address. All but ``ts.net`` do not exist in public DNS. Anyone can get a name
#: under ``ts.net`` (Tailscale), but Tailscale decides which address it has.
#:
#: 自分のサーバーでページを配ってから向き先を変える、ということが誰にもできない名前の
#: 末尾。``ts.net`` 以外は公開のDNSに存在しない。``ts.net`` (Tailscale)の名前は誰でも
#: 取れるが、向き先のアドレスはTailscaleが決める。
_LOCAL_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
    ".lan",
    ".home",
    ".corp",
    ".test",
    ".ts.net",
)

_STARTED_AT = time.time()

#: Least time between two saves of the accounts' readings while requests flow.
#: The file is also written on shutdown, so this only bounds what a crash loses.
#: リクエストが流れている間、アカウントの観測値を保存する最短の間隔(秒)。
#: 終了時にも書き出すので、これは異常終了で失われる範囲を抑えるためのもの。
_STATE_SAVE_INTERVAL_SECONDS = 30.0

#: How long the profile names matched to tracked accounts are reused.
#: 追跡中のアカウントに対応付けたプロファイル名を使い回す時間(秒)。
_PROFILE_NAMES_TTL_SECONDS = 60.0

#: Labels the dashboard needs, mapped onto the keys its JavaScript reads.
#: Most are shared with the TUI so the two views cannot drift in wording.
#:
#: ダッシュボードが必要とする文言と、JavaScript側のキーの対応表。
#: 大半はTUIと共通のキーを指しており、二つの画面で文言がずれないようにしている。
_DASHBOARD_LABELS: dict[str, str] = {
    "badge_anthropic": "dashboard.badge.anthropic",
    "badge_fallback": "dashboard.badge.fallback",
    "badge_offline": "dashboard.badge.offline",
    "refresh": "dashboard.refresh",
    "paused": "dashboard.paused",
    "unreachable": "dashboard.unreachable",
    "failed_suffix": "dashboard.failed_suffix",
    "policy": "dashboard.policy",
    "uptime": "dashboard.uptime",
    "mark_fallback": "dashboard.mark.fallback",
    "mark_recovery": "dashboard.mark.recovery",
    "ollama_sub": "dashboard.ollama.sub",
    "estimate_note": "dashboard.ollama.estimate_note",
    "usage_problem": "monitor.row.usage_problem",
    "problem_session_expired": "monitor.ollama.problem.session_expired",
    "problem_page_not_understood": "monitor.ollama.problem.page_not_understood",
    "problem_api_no_utilization": "monitor.ollama.problem.api_no_utilization",
    "session_expires": "monitor.row.session_expires",
    "session_days_left": "monitor.session.days_left",
    "session_expired": "monitor.session.expired",
    "waiting": "monitor.waiting.body",
    "thresholds": "monitor.footer.thresholds",
    "fallback_off": "monitor.footer.fallback_off",
    "unavailable_not_configured": "monitor.ollama.unavailable.not_configured",
    "unavailable_no_allocation": "monitor.ollama.unavailable.no_allocation",
    "unavailable_payment_required": "monitor.ollama.unavailable.payment_required",
    "reset_in": "monitor.reset.in",
    "reset_days": "monitor.reset.days",
    "reset_hours": "monitor.reset.hours",
    "reset_minutes": "monitor.reset.minutes",
    "window_5h": "monitor.row.window_5h",
    "window_7d": "monitor.row.window_7d",
    "window_7d_fable": "monitor.row.window_7d_fable",
    "fable_observed": "monitor.row.fable_observed",
    "session_window": "monitor.row.session_window",
    "weekly_window": "monitor.row.weekly_window",
    "requests": "monitor.row.requests",
    "tokens": "monitor.row.tokens",
    "observed_at": "monitor.col.observed_at",
    "top_models": "monitor.row.top_models",
    "relayed": "monitor.row.relayed",
    "consecutive_failures": "monitor.row.consecutive_failures",
    "last_status": "monitor.row.last_status",
    "last_error": "monitor.row.last_error",
    "source_headers": "monitor.source.headers",
    "source_usage_api": "monitor.source.usage_api",
    "language_name": "dashboard.language.name",
}

#: Rendered pages keyed by language. The page is static once built, and it is
#: served on every browser refresh, so building it once is worth the dict.
#: 言語ごとの描画済みページ。組み立て後は不変で、ブラウザの更新のたびに
#: 返すものなので、一度だけ組み立てて使い回す。
_dashboard_cache: dict[str, str] = {}


def _all_labels() -> dict[str, dict[str, str]]:
    """Build the dashboard's labels in every supported language.

    All of them ship in the page so the language switcher can work without a
    round trip. The whole catalog is a few hundred bytes, far less than the
    reload it saves.

    ダッシュボードの文言を、対応するすべての言語ぶん組み立てる。
    言語切替を通信なしで行えるよう、すべてをページに載せる。カタログ全体でも
    数百バイトで、再読み込み1回よりはるかに軽い。
    """
    # カタログの参照はプロセス全体の言語設定に従うため、順に切り替えて引き、
    # 必ず元へ戻す。TUIやログの言語を巻き添えにしないため。
    # Catalog lookups follow the process-wide language, so switch through each
    # in turn and always switch back: the TUI and the logs must not be dragged
    # along by what a browser asked for.
    previous = get_language()
    try:
        labels = {}
        for language in supported_languages():
            set_language(language)
            labels[language] = {name: t(key) for name, key in _DASHBOARD_LABELS.items()}
    finally:
        set_language(previous)
    return labels


def render_dashboard(language: str | None = None) -> str:
    """Return the dashboard page, opening in ``language``.

    Placeholders are substituted rather than templated so that the ``.html``
    file stays valid, editable HTML on its own. ``language`` only picks which
    of the bundled languages the page starts in - the viewer can switch freely
    afterwards - and defaults to the process locale.

    ``language`` で開くダッシュボードのHTMLを返す。
    テンプレートエンジンを使わずプレースホルダ置換にしているのは、``.html``
    ファイル単体でも正しいHTMLとして編集・確認できるようにするため。
    ``language`` は同梱された言語のうちどれで開くかを決めるだけで(閲覧者は後から
    自由に切り替えられる)、既定はプロセスのロケール。
    """
    language = language or get_language()
    cached = _dashboard_cache.get(language)
    if cached is not None:
        return cached

    # ``{...}`` を含むCSS/JSと衝突しないよう、str.format ではなく置換を使う。
    # Plain replacement, not str.format: the CSS and JS are full of braces.
    source = resources.files(__package__).joinpath("dashboard.html").read_text(encoding="utf-8")
    page = source.replace("__CS_LANG__", language).replace(
        # ``</script>`` がラベル中に現れてもHTMLを壊さないよう、``/`` を退避する。
        # Escape ``/`` so a label containing ``</script>`` cannot break out.
        "__CS_LABELS__",
        json.dumps(_all_labels(), ensure_ascii=False).replace("</", "<\\/"),
    )
    _dashboard_cache[language] = page
    return page


def _resolve_policy(name: str) -> RoutingPolicy:
    """Map a configured policy name onto :class:`RoutingPolicy`, warning if unknown.

    設定されたポリシー名を :class:`RoutingPolicy` に対応付ける。未知なら警告する。
    """
    try:
        return RoutingPolicy(name)
    except ValueError:
        logger.warning(
            "unknown routing.policy %r; falling back to %s",
            name,
            RoutingPolicy.ANTHROPIC_FIRST.value,
        )
        return RoutingPolicy.ANTHROPIC_FIRST


def _requested_model(body: bytes) -> str | None:
    """Read the ``model`` field out of a request body, or ``None`` if unreadable.

    リクエストボディから ``model`` フィールドを読む。読めなければ ``None``。
    """
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    model = data.get("model")
    return model if isinstance(model, str) else None


def _rewrite_model(body: bytes, model: str) -> bytes:
    """Return ``body`` with its ``model`` field replaced by ``model``.

    ``body`` の ``model`` フィールドを ``model`` で置き換えたものを返す。
    """
    data = json.loads(body)
    data["model"] = model
    return json.dumps(data).encode("utf-8")


def _from_another_web_page(request: Request) -> bool:
    """Whether a browser sent this on behalf of a page the proxy did not serve.

    Requests sent to Ollama carry the API key from the config, so without this
    any page open in a browser on this machine could spend its quota: a
    ``text/plain`` POST is sent without asking first. Browsers put an
    ``Origin`` on such a request; Claude Code sends none.

    ブラウザが、このプロキシのものではないページのために送ったリクエストかどうか。
    Ollamaへ送るリクエストには設定のAPIキーが付く。この確認が無いと、この機械の
    ブラウザで開いているどのページからでも、その枠を使えてしまう(``text/plain`` の
    POSTは事前確認なしに送られるため)。ブラウザはそうしたリクエストに ``Origin`` を
    付ける。Claude Codeは付けない。
    """
    origin = request.headers.get("origin")
    if origin is None:
        return False
    if origin == "null":
        # サンドボックス化されたiframeなど / a sandboxed iframe, for one
        return True
    scheme, _, host = origin.lower().partition("://")
    return scheme in ("http", "https") and host != request.headers.get("host", "").lower()


def _host_name(host: str) -> str:
    """The name in a ``Host`` header: lower case, no port, no trailing dot; "" if unreadable.

    ``Host`` ヘッダーの中の名前。小文字にし、ポートと末尾のドットを除く。読めなければ空。
    """
    if any(char in host for char in "/?#@\\"):
        return ""
    try:
        return (urlsplit(f"//{host}").hostname or "").rstrip(".")
    except ValueError:
        return ""


def _is_trusted_host(host: str | None, allowed_hosts: Iterable[str]) -> bool:
    """Whether ``Host`` holds a name that DNS rebinding cannot produce.

    A website can point its own domain name at this machine; its pages then
    count as the proxy's own, and ``Origin`` matches ``Host``. That takes a
    name whose address the attacker decides, so IP addresses, names without a
    dot and :data:`_LOCAL_SUFFIXES` are safe. Browsers always send ``Host``,
    and ``X-Forwarded-Host`` is ignored since such a page could set it.

    ``Host`` が、DNSリバインディングでは現れない名前かどうか。
    Webサイトは自分のドメイン名の向き先をこの機械に変えられる。するとそのページは
    プロキシ自身のページとして扱われ、``Origin`` も ``Host`` と一致する。これには
    攻撃者が向き先を決められる名前が必要なので、IPアドレス・ドットの無い名前・
    :data:`_LOCAL_SUFFIXES` は安全とみなす。ブラウザは必ず ``Host`` を送る。
    ``X-Forwarded-Host`` はそうしたページからも付けられるため見ない。
    """
    if not host:
        return True
    name = _host_name(host)
    if not name:
        return False
    if "." not in name or name.endswith(_LOCAL_SUFFIXES):
        return True
    if name in {_host_name(allowed) for allowed in allowed_hosts}:
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def _forbidden(message: str) -> JSONResponse:
    """A 403 in the shape of an Anthropic API error, which Claude Code can display.

    Claude Codeが表示できる、Anthropic APIのエラーの形をした403。
    """
    return JSONResponse(
        {"type": "error", "error": {"type": "permission_error", "message": message}},
        status_code=403,
    )


def _anthropic_status(tracker: QuotaTracker) -> dict[str, object]:
    """Describe one tracker's latest Anthropic reading for the status endpoint.

    1つのトラッカーが持つ直近のAnthropic観測値を、ステータスAPI用の形にする。
    """
    snapshot = tracker.last_snapshot
    return {
        "utilization_5h": snapshot.utilization_5h if snapshot else None,
        "utilization_7d": snapshot.utilization_7d if snapshot else None,
        "requests_remaining_ratio": snapshot.requests_remaining_ratio if snapshot else None,
        "tokens_remaining_ratio": snapshot.tokens_remaining_ratio if snapshot else None,
        "remaining_ratio": snapshot.remaining_ratio() if snapshot else None,
        "observed_at": snapshot.observed_at if snapshot else None,
        # 各ウィンドウのリセット時刻(エポック秒)と、この観測値の取得元。
        # When each window resets (epoch seconds), and where the reading came from.
        "reset_5h": snapshot.reset_5h if snapshot else None,
        "reset_7d": snapshot.reset_7d if snapshot else None,
        "source": snapshot.source if snapshot else None,
        # Fableだけの週次枠。Fableへのリクエストの応答でしか更新されないため、
        # その値がいつのものかも併せて返す。一度も観測していなければ None。
        # フェイルオーバーの判定(remaining_ratio)には含まれない。
        # The Fable-only weekly allowance. It is refreshed only by responses to
        # Fable requests, so its own observation time comes with it; None until
        # one has been seen. Not part of the failover decision (remaining_ratio).
        "utilization_7d_fable": snapshot.utilization_7d_fable if snapshot else None,
        "reset_7d_fable": snapshot.reset_7d_fable if snapshot else None,
        "observed_at_7d_fable": snapshot.observed_at_7d_fable if snapshot else None,
    }


def _account_status(account: Account, label: str) -> dict[str, object]:
    """Describe one account for the status endpoint.

    Identifiers only - never the credential, nor anything derived from it that
    could stand in for it.

    1つのアカウントをステータスAPI用の形にする。
    載せるのは識別子だけで、認証情報そのものや、その代わりに使えるものは載せない。
    """
    tracker = account.tracker
    return {
        "id": account.id,
        # 表示用の短い名前。設定の accounts に対応するプロファイルがあれば、
        # 呼び出し側でその名前に差し替えられる(name も併せて入る)。
        # A short name for display. When a profile in the config's accounts
        # matches, the caller replaces it with that profile's name (and sets name).
        "label": label,
        "name": None,
        "account_uuid": account.account_uuid,
        "organization_id": account.organization_id,
        "mode": tracker.mode.value,
        "reason": tracker.last_reason,
        "last_switch_at": tracker.last_switch_at,
        "last_request_at": account.last_request_at,
        "anthropic": _anthropic_status(tracker),
    }


def create_app(
    settings: Settings,
    backends: ProxyBackends | None = None,
    *,
    config_path: Path | None = None,
) -> FastAPI:
    """Build the app. ``backends`` is exposed so tests can inject a mock.

    ``config_path`` is the file ``settings`` came from. When given, its
    ``accounts`` section is re-read as it changes, so freezing an account takes
    effect without a restart.

    アプリを構築する。``backends`` はテストからモック注入するために公開している。
    ``config_path`` は ``settings`` の読み込み元のファイル。指定すると、その
    ``accounts`` 節を変更のたびに読み直す(アカウントの凍結が再起動なしで効く)。
    """
    backends = backends or ProxyBackends(settings)
    # 凍結されたアカウントの判定と、プロファイル名の表示に使う最新の accounts 節。
    # The live accounts section: for frozen accounts, and for the names shown.
    accounts_watcher = AccountsConfigWatcher(config_path, settings.accounts)

    def _is_frozen(account: Account) -> bool:
        return accounts_watcher.is_frozen(account.organization_id, account.account_uuid)

    routing = settings.routing
    # 未知のポリシー名は既定(anthropic_first)に倒す。設定ミスで起動できなく
    # なるより、従来どおりの安全側で動く方が望ましい。
    # An unknown policy name falls back to the default: running with the
    # original behaviour beats refusing to start over a config typo.
    policy = _resolve_policy(routing.policy)
    # Ollamaの状態は全アカウントで1つ。Anthropicのquotaはアカウントごとに別なので、
    # トラッカーはアカウントごとに作り、Ollamaの状態だけを共有させる。
    # One Ollama state for all accounts. Anthropic's quota is per account, so
    # each account gets a tracker of its own, sharing only the Ollama state.
    ollama_state = OllamaState()

    def _make_tracker() -> QuotaTracker:
        return QuotaTracker(
            fallback_threshold_pct=settings.quota.fallback_threshold_pct,
            recovery_threshold_pct=settings.quota.recovery_threshold_pct,
            policy=policy,
            ollama_min_remaining_pct=routing.ollama_min_remaining_pct,
            balance_session_floor_pct=routing.balance_session_floor_pct,
            balance_margin_pct=routing.balance_margin_pct,
            anthropic_priority_weight=routing.anthropic_priority_weight,
            ollama_failure_threshold=routing.ollama_failure_threshold,
            reverse_failover_min_5h_pct=routing.reverse_failover_min_5h_pct,
            reverse_failover_cooldown_seconds=routing.reverse_failover_cooldown_seconds,
            ollama_state=ollama_state,
        )

    accounts = AccountRegistry(_make_tracker)
    if settings.quota.persist_readings:
        # 前回までの観測値を復元する。再起動の直後から、リクエストを待たずに
        # 各アカウントの残量を表示・参照できるようにするため。
        # Bring back the readings from the last run, so each account's headroom
        # can be shown and consulted straight after a restart.
        restored = accounts.restore_state(load_state())
        if restored:
            logger.info("restored the last quota readings of %d account(s)", restored)
    state_saved_at = 0.0

    def _save_readings(*, force: bool = False) -> None:
        nonlocal state_saved_at
        if not settings.quota.persist_readings:
            return
        now = time.time()
        if not force and now - state_saved_at < _STATE_SAVE_INTERVAL_SECONDS:
            return
        state_saved_at = now
        save_state(accounts.export_state())

    if not settings.ollama.api_key:
        # APIキーが無ければOllamaへは送れない。フェイルオーバー先が無いものとして
        # 扱い、監視画面にもOllama側を出さない。
        # Without an API key nothing can be sent to Ollama: there is no failover
        # target, and the monitoring views leave the Ollama side out.
        accounts.mark_ollama_unavailable("not_configured")
    # 名前でのルーティング(直結)は、quotaによるルーティングとは独立している。
    # レジストリはプロキシとバックグラウンドの取得処理で共有する。
    # Name-based (direct) routing is independent of quota-based routing.
    # The registry is shared between the proxy and the background refresh.
    direct_models = DirectModelRegistry(settings.direct_models)
    recovery_probe = RecoveryProbe(settings, backends, accounts, direct_models, skip_account=_is_frozen)

    @asynccontextmanager
    async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
        # Ollamaの残量は設定のAPIキーだけで読めるため、最初のリクエストを待たずに
        # 起動時点から把握しておく。この値が無いと「枯渇したOllamaへ送らない」
        # ガードが判定材料を持てず、起動後の最初の1件がちょうどそこを踏む。
        # Ollama's headroom needs only the configured API key, so read it from
        # startup rather than waiting for the first request: without it the
        # guard against routing into an exhausted Ollama has nothing to judge
        # on, and the very first request after startup is what meets that gap.
        recovery_probe.start()
        yield
        # Shut down the background probe and the HTTP clients on exit.
        # 終了時にバックグラウンドプローブとHTTPクライアントを片付ける。
        await recovery_probe.stop()
        await backends.aclose()
        # 最後の観測値を残して終わる(次回の起動で復元する)。
        # Leave the last readings behind for the next start to restore.
        _save_readings(force=True)

    app = FastAPI(title="claude-spillway", lifespan=_lifespan)
    app.state.backends = backends
    app.state.accounts = accounts
    # 起動時からあるアカウントのトラッカー。アカウントが1つだけなら、これが
    # 唯一のトラッカーである。
    # The tracker of the account that exists from startup - the only tracker
    # there is while a single account uses the proxy.
    app.state.tracker = accounts.primary.tracker
    app.state.recovery_probe = recovery_probe
    app.state.direct_models = direct_models
    app.state.settings = settings

    if settings.listen.allowed_networks:
        # どの経路よりも先に確かめるよう、ルートごとではなくミドルウェアで掛ける。
        # A middleware rather than a check per route, so that no path is left out.
        app.add_middleware(
            NetworkFilterMiddleware,
            allowed=AllowedNetworks(settings.listen.allowed_networks),
            refusal=_forbidden(
                "claude-spillway does not accept connections from this address. To allow it, add it "
                'to listen.allowed_networks in the claude-spillway config ("loopback" for the machine '
                'the proxy runs on) and restart it. If you connect over Tailscale and "tailscale" is '
                "already there, the proxy's log says why it was refused."
            ),
        )

    # プロファイルの識別子はファイルから読むため、ステータスの取得のたびには読まず、
    # 追跡中のアカウントの顔ぶれが変わるか、一定時間が経ったときだけ読み直す。
    # Profile identities come from files, so they are not re-read on every
    # status poll: only when the set of tracked accounts changes, or after a while.
    names_cache: dict[str, object] = {"key": None, "at": 0.0, "names": {}}

    def _profile_names(tracked: list[dict[str, object]]) -> dict[str, str]:
        current_accounts = accounts_watcher.accounts
        if not current_accounts.profiles or not tracked:
            return {}
        # 設定を読み直したら(版が変わったら)名前も引き直す。
        # A re-read config (a new version) means the names are looked up again.
        key = (accounts_watcher.version, *(item["id"] for item in tracked))
        now = time.time()
        if names_cache["key"] != key or now - float(names_cache["at"]) > _PROFILE_NAMES_TTL_SECONDS:  # type: ignore[arg-type]
            names_cache.update(
                key=key, at=now, names=profile_names_by_account(current_accounts, tracked)
            )
        return names_cache["names"]  # type: ignore[return-value]

    def _refuse_unknown_host(request: Request) -> JSONResponse | None:
        """The refusal for a request under a domain name nobody vouched for, else ``None``.

        誰も許可していないドメイン名で届いたリクエストへの拒否の応答。問題なければ ``None``。
        """
        host = request.headers.get("host")
        if _is_trusted_host(host, (*settings.listen.allowed_hosts, settings.listen.host)):
            return None
        logger.warning("refused a request for the unknown host name %r", host)
        return _forbidden(
            f"claude-spillway does not know the host name {host}. If it is yours, add it to "
            "listen.allowed_hosts in the claude-spillway config (without the port) and restart it. "
            "Opening it by IP address works without that."
        )

    @app.get("/_spillway/status")
    async def status(request: Request) -> JSONResponse:
        """Monitoring endpoint (used by the TUI) reporting mode and quota readings.

        現在のバックエンドモードやquota観測値を返す監視用エンドポイント(TUIから利用)。
        """
        if (refusal := _refuse_unknown_host(request)) is not None:
            return refusal
        # 最上位の mode / reason / anthropic は、直近にリクエストを送ってきた
        # アカウントのもの。アカウントが1つだけなら従来とまったく同じ内容になる。
        # 全アカウントの内訳は accounts に並べる。
        # The top-level mode / reason / anthropic describe the account that most
        # recently sent a request - exactly what they always were while there
        # is a single account. Every account is listed under ``accounts``.
        # リセット時刻を過ぎた窓は回復済みとして表示する(誰も更新していない
        # アカウントの古い数値を、そのまま見せないため)。
        # Windows past their reset are shown as replenished, rather than
        # showing stale numbers for an account nobody has refreshed.
        for account in accounts.accounts:
            account.tracker.roll_over()
        accounts.roll_over_ollama()
        current = accounts.current
        tracker = current.tracker
        ollama_snapshot = accounts.ollama_snapshot
        stats = backends.ollama_stats
        # 凍結中のアカウントは監視の対象外なので、一覧に載せない。
        # Frozen accounts are not being watched, so they are left off the list.
        tracked = [
            _account_status(account, accounts.label(account))
            for account in accounts.accounts
            if account.identified and not _is_frozen(account)
        ]
        # 設定でアカウントに名前が付いていれば、識別子の断片の代わりにそれを表示する。
        # Where the config names an account, show that instead of an identifier's head.
        for account_id, name in _profile_names(tracked).items():
            for item in tracked:
                if item["id"] == account_id:
                    item["name"] = item["label"] = name
        return JSONResponse(
            {
                "mode": tracker.mode.value,
                # なぜ今このモードなのか。切替の理由を後から追えるようにする。
                # Why the current mode was chosen, so a switch can be explained.
                "reason": tracker.last_reason,
                "policy": tracker.policy.value,
                "uptime_seconds": time.time() - _STARTED_AT,
                "last_switch_at": tracker.last_switch_at,
                "thresholds": {
                    "fallback_pct": settings.quota.fallback_threshold_pct,
                    "recovery_pct": settings.quota.recovery_threshold_pct,
                },
                "anthropic": _anthropic_status(tracker),
                # このプロキシを通った各Claudeアカウント。quotaとフェイルオーバーの
                # 状態はアカウントごとに別である。まだ何も通っていなければ空。
                # Each Claude account that has sent traffic through this proxy;
                # quota and failover state are per account. Empty until one has.
                "accounts": tracked,
                "ollama": {
                    # フェイルオーバー先として使えるか。false の間はフェイルオーバー
                    # せず、監視画面もOllama側を表示しない。理由は
                    # quota.OLLAMA_UNAVAILABLE_REASONS のいずれか。
                    # Whether Ollama can serve as the failover target. While
                    # false the proxy never fails over and the views hide the
                    # Ollama side; the reason is one of
                    # quota.OLLAMA_UNAVAILABLE_REASONS.
                    "available": accounts.ollama_unavailable_reason is None,
                    "unavailable_reason": accounts.ollama_unavailable_reason,
                    # Account-wide usage, read from the ollama.com settings page
                    # (or, without a session cookie, Ollama's usage endpoint).
                    # ollama.comの設定ページ(セッションCookie未設定時は使用量
                    # エンドポイント)から読んだアカウント全体の使用状況。
                    "session_utilization": (
                        ollama_snapshot.session_utilization if ollama_snapshot else None
                    ),
                    "weekly_utilization": (
                        ollama_snapshot.weekly_utilization if ollama_snapshot else None
                    ),
                    "remaining_ratio": ollama_snapshot.remaining_ratio() if ollama_snapshot else None,
                    "observed_at": ollama_snapshot.observed_at if ollama_snapshot else None,
                    # 予測リセット時刻。利用率の上昇から求めた「リセットが確実に
                    # 済んでいる上限」であり、真の値はこれより早い可能性がある。
                    # Estimated resets: an upper bound derived from utilization
                    # rises. The true reset may be much earlier than either.
                    "estimated_session_reset": (
                        ollama_snapshot.estimated_session_reset if ollama_snapshot else None
                    ),
                    "estimated_weekly_reset": (
                        ollama_snapshot.estimated_weekly_reset if ollama_snapshot else None
                    ),
                    # 設定ページから読んだ実測のリセット時刻。推定値より優先して表示する。
                    # Measured resets from the settings page; shown in preference to estimates.
                    "session_reset": ollama_snapshot.session_reset if ollama_snapshot else None,
                    "weekly_reset": ollama_snapshot.weekly_reset if ollama_snapshot else None,
                    # 使用率を読めない理由(Cookie失効など)。読めていれば None。
                    # Why utilization cannot be read (stale cookie, ...), else None.
                    "usage_problem": recovery_probe.ollama_usage_problem,
                    # ollama.comセッションの有効期限(ollama-login で保存した場合のみ)。
                    # Expiry of the ollama.com session (only when saved by ollama-login).
                    "session_expires": recovery_probe.ollama_session_expires,
                    "weekly_models": (
                        [{"name": n, "request_count": c} for n, c in ollama_snapshot.weekly_models]
                        if ollama_snapshot
                        else []
                    ),
                    # このプロキシが中継した分だけの自己計測値。
                    # Self-measured counters covering only what this proxy relayed.
                    "requests_sent": stats.requests_sent,
                    "requests_failed": stats.requests_failed,
                    "consecutive_failures": stats.consecutive_failures,
                    "last_request_at": stats.last_request_at,
                    "last_status_code": stats.last_status_code,
                    "last_error": stats.last_error,
                },
                "direct_models": {
                    # 名前によるルーティングの状況。quotaとは独立した経路なので、
                    # 件数も ollama の中継カウンタとは別に持つ。
                    # Name-based routing. It is a path independent of quota, so
                    # its counters are kept apart from the relay counters above.
                    "enabled": direct_models.enabled,
                    "models": direct_models.discovered,
                    "discovered_at": direct_models.discovered_at,
                    "requests_sent": stats.direct_requests_sent,
                    "requests_failed": stats.direct_requests_failed,
                },
            }
        )

    # ``/_spillway`` と ``/_spillway/`` の両方を明示的に登録する。末尾スラッシュの
    # 自動リダイレクトは「どのルートにも一致しなかった場合」にしか働かず、ここでは
    # 下の総当たりルートが先に拾ってAnthropicへ中継されてしまうため。
    # Both spellings are registered explicitly: FastAPI's trailing-slash redirect
    # only fires when nothing matched, and here the catch-all below would match
    # first and relay the request to Anthropic.
    @app.get("/_spillway", include_in_schema=False)
    @app.get("/_spillway/", include_in_schema=False)
    async def dashboard(request: Request) -> Response:
        """Serve the browser dashboard that renders the status endpoint.

        ステータスAPIを可視化するブラウザ用ダッシュボードを返す。
        """
        if (refusal := _refuse_unknown_host(request)) is not None:
            return refusal
        # ブラウザの希望言語を優先する。このプロセスは通常systemdユーザーサービス
        # として動いており、その LANG は利用者のロケールを反映しない(C.UTF-8 になる)。
        # 該当が無ければプロセスのロケールに戻す。
        # Prefer what the browser asks for: this process usually runs as a
        # systemd user service, whose LANG does not reflect the person's locale
        # (it is C.UTF-8). Fall back to the process locale when nothing matches.
        language = negotiate_language(request.headers.get("accept-language"))
        return HTMLResponse(
            render_dashboard(language),
            headers={
                # 更新のたびに取り直させる。バージョンアップ後に古いページが残ると、
                # 表示だけ古いという分かりにくい状態になるため。
                # Always refetch: a stale page after an upgrade is confusing.
                "Cache-Control": "no-store",
                # 言語ごとに内容が変わることを、間に入る何かにも伝えておく。
                # Tell any intermediary that the body varies by language.
                "Vary": "Accept-Language",
            },
        )

    @app.exception_handler(ClientGoneError)
    async def client_gone(request: Request, exc: ClientGoneError) -> Response:
        """End a request whose client has left; nobody receives this response.

        クライアントが去ったリクエストを終える。この応答を受け取る相手はいない。
        """
        logger.debug("the client disconnected before the upstream answered")
        return Response(status_code=499)

    @app.exception_handler(httpx.HTTPError)
    async def upstream_unreachable(request: Request, exc: httpx.HTTPError) -> JSONResponse:
        """Say what went wrong when an upstream gives no answer at all.

        Without this the client gets a bare "Internal Server Error", which
        reads as a bug in the proxy when the network is down. Claude Code
        retries a 502 or 504 just as it does a 500.

        上流から応答が得られなかったときに、何が起きたかを伝える。
        これが無いと本文が "Internal Server Error" だけの500になり、ネットワークの
        障害がプロキシの不具合に見える。Claude Codeは502・504も500と同じく再試行する。
        """
        timed_out = isinstance(exc, httpx.TimeoutException)
        try:
            host = exc.request.url.host
        except RuntimeError:
            # 送る前に失敗した場合、例外にリクエストが付いていない
            # Failed before anything was sent, so no request is attached
            host = "the upstream"
        reason = str(exc) or type(exc).__name__
        logger.warning("no answer from %s: %s", host, reason)
        what = "did not answer in time" if timed_out else "cannot be reached"
        return JSONResponse(
            {
                "type": "error",
                "error": {
                    "type": "api_error",
                    "message": f"claude-spillway: {host} {what} ({reason})",
                },
            },
            status_code=504 if timed_out else 502,
        )

    @app.api_route(
        "/{full_path:path}",
        methods=["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH"],
    )
    async def proxy(full_path: str, request: Request) -> Response:
        if _from_another_web_page(request):
            logger.warning("refused a request sent by a web page (origin %r)", request.headers["origin"])
            return _forbidden("claude-spillway does not accept requests from other web pages")
        # ホスト名を確かめるのは Origin があるときだけにする。Ollamaの枠を使えるのは
        # POSTだけで、ブラウザはPOSTに必ず Origin を付ける。Claude Codeは付けないので、
        # どんな名前のプロキシを経由していても、更新でつながらなくなることがない。
        # The host name matters only when there is an Origin: only a POST can
        # spend the Ollama quota, and browsers put an Origin on every POST.
        # Claude Code sends none, so it keeps working under any name.
        if "origin" in request.headers and (refusal := _refuse_unknown_host(request)) is not None:
            return refusal
        body = await request.body()
        header_map = {k.lower(): v for k, v in request.headers.items()}

        is_failover_target = request.method == "POST" and full_path == _FAILOVER_PATH
        is_count_tokens = request.method == "POST" and full_path == _COUNT_TOKENS_PATH

        # どのClaudeアカウントのリクエストかを特定する。新しいアカウントを作るのは
        # 推論リクエストのときだけにする。アカウントの識別子を運んでいるのは
        # その本文だけで、他のリクエストから作ると、同じアカウントを二重に
        # 数えてしまうため。それ以外のリクエストは、既知の認証情報なら
        # そのアカウントに帰属させ、未知なら帰属させない(None)。
        # Work out which Claude account this request belongs to. A new account
        # is only ever started from an inference request: its body is the one
        # place the account's identity travels, and starting one from anything
        # else would count the same account twice. Other requests are
        # attributed when their credential is already known, and left
        # unattributed (None) otherwise.
        account: Account | None = accounts.resolve(
            header_map,
            (lambda: parse_account_uuid(body)) if is_failover_target else None,
            create=is_failover_target,
        )
        tracker = account.tracker if account is not None else None
        if tracker is not None:
            # 経路を決める前に、リセット済みの窓を回復扱いにする。更新されないまま
            # フォールバックに残っていたアカウントが、quotaの戻った後もOllamaへ
            # 送り続けないようにするため。
            # Before routing, count windows past their reset as replenished, so
            # an account left in fallback with nothing refreshing it does not
            # keep sending to Ollama after its quota came back.
            tracker.roll_over()
            accounts.roll_over_ollama()

        # 直結判定はquotaより先に行う。Ollamaにしか存在しないモデル名は、
        # Anthropicへ中継しても404にしかならず、quotaの残量とは無関係だからである。
        # Direct routing is decided ahead of quota: a model name that exists
        # only on Ollama can only ever 404 at Anthropic, whatever quota says.
        requested_model: str | None = None
        if is_failover_target or is_count_tokens:
            requested_model = _requested_model(body)
        is_direct = direct_models.is_direct(requested_model)

        if is_count_tokens and is_direct:
            # Claude Codeは選択中のモデル名でトークン数を問い合わせるが、
            # Anthropicは知らない名前に404を返し、コンテキスト残量の表示が
            # 盲目になる。既知のモデルへ差し替えて中継し、別トークナイザによる
            # 概算を返す。Ollamaへは投げない(互換シムが不安定なため)。
            # Claude Code counts tokens under the selected model, and Anthropic
            # 404s on a name it does not know, leaving the context meter blind.
            # Relay it under a known model instead, giving an approximate count
            # from a different tokenizer. Ollama is never asked: its shim is
            # unstable for this endpoint.
            stand_in = settings.direct_models.count_tokens_stand_in
            if stand_in:
                logger.debug(
                    "count_tokens for direct model %r relayed as %r",
                    requested_model,
                    stand_in,
                )
                body = _rewrite_model(body, stand_in)

        if is_failover_target and is_direct:
            # ユーザーがOllama側のモデルを名指ししている。quotaの状態や
            # tracker.mode に関わらずOllamaへ送り、結果をquota判断にも
            # 反映させない(この結果はAnthropicの残量について何も語らないため)。
            # The user named an Ollama-side model. Send it to Ollama whatever
            # quota and tracker.mode say, and keep the outcome out of the quota
            # decision: it tells us nothing about Anthropic's headroom.
            assert requested_model is not None
            target_model = direct_models.outbound_name(requested_model)
            logger.info("routing %r directly to ollama cloud", requested_model)
            response = await backends.forward_to_ollama(
                request,
                body,
                target_model if target_model != requested_model else None,
                direct=True,
            )
            return to_streaming_response(response)

        # Ollama側に代わりになるものが無いモデル(設定で指定。例: Fable)は、
        # フォールバック中でもAnthropicへ送り続ける。quotaが尽きていればAnthropicの
        # レート制限エラーがそのまま返るが、質の違うモデルに黙って差し替えるよりよい。
        # その応答はAnthropicの残量の観測にもなるので、回復の検知にも役立つ。
        # Models nothing on Ollama can stand in for (named in the config - Fable,
        # say) keep going to Anthropic even in fallback. With the quota gone
        # Anthropic's rate-limit error comes back as is, which beats silently
        # swapping in a model of a different calibre; and that response is a
        # reading of Anthropic's headroom too, so it helps notice recovery.
        stays_on_anthropic = (
            is_failover_target
            and requested_model is not None
            and any(
                fnmatch.fnmatchcase(requested_model, pattern)
                for pattern in settings.routing.anthropic_only_models
            )
        )

        if (
            is_failover_target
            and not stays_on_anthropic
            and account is not None
            and tracker is not None
            and tracker.mode is BackendMode.FALLBACK
        ):
            target_model = (
                settings.model_mapping.resolve(requested_model) if requested_model else None
            )
            try:
                response = await backends.forward_to_ollama(request, body, target_model)
            finally:
                # Ollamaが続けて失敗しているなら、Anthropicへ戻すかをトラッカーが判断する。
                # 例外で抜ける場合も通したいので finally に置く。
                # Let the tracker decide whether to go back to Anthropic when Ollama
                # keeps failing. In `finally` so it also runs when this raises.
                failures = backends.ollama_stats.consecutive_failures
                # Ollamaの不調はどのアカウントにも関わるため、全アカウントに伝える。
                # A struggling Ollama concerns every account, so all are told.
                previous_mode = tracker.mode
                new_mode = accounts.note_ollama_failures(failures, account)
                if new_mode is not previous_mode:
                    logger.warning(
                        "ollama failed %d times in a row; switching backend %s -> %s",
                        failures,
                        previous_mode.value,
                        new_mode.value,
                    )
            if response.status_code != 402:
                return to_streaming_response(response)
            # 402 = このアカウントには支払える枠が無い。何度送っても同じ結果になる
            # ため、連続失敗の回数を待たずにOllamaを行き先から外す。このリクエストも
            # 402のまま返さず、下のAnthropic経路へ送り直す。Anthropicが尽きていれば
            # そちらの429が返るが、そのほうが実態(Anthropicのquota切れ)を正しく伝える。
            # 402 means the account has nothing to pay with, and retrying cannot
            # change that: take Ollama out of the running now rather than after
            # a run of failures. This request is not answered with the 402
            # either - it falls through to the Anthropic path below. If
            # Anthropic is spent its 429 comes back instead, which is the truer
            # account of what is wrong.
            await response.aclose()
            accounts.mark_ollama_unavailable(
                "payment_required", retry_after_seconds=OLLAMA_PAYMENT_RETRY_SECONDS
            )
            logger.warning(
                "ollama answered 402 (payment required); failover is off for %.0f minutes "
                "and this request is re-sent to anthropic",
                OLLAMA_PAYMENT_RETRY_SECONDS / 60,
            )

        # ここに来るのは、フェイルオーバー対象外のリクエスト、Anthropicモードの
        # リクエスト、Anthropicに留める指定のモデルへのリクエスト、または
        # Ollamaが402を返して送り直すリクエストのいずれか。
        # Reached by requests that are not failover targets, by those arriving
        # in ANTHROPIC mode, by those for a model that stays on Anthropic, and
        # by those Ollama just answered with a 402.
        response, snapshot = await backends.forward_to_anthropic(request, body)
        if response.status_code in (401, 403):
            # 認証に失敗した応答は、quotaについて何も語らない。観測値として取り込むと、
            # 使用率の無い空の観測で直前の値を消してしまい、拒否された認証情報を
            # プローブ用に控えることにもなる。何も記録せずにそのまま返す。
            # A response that failed authentication says nothing about quota.
            # Taken in, its empty reading would wipe the last real one, and the
            # rejected credential would be stashed for probing. Relay it and
            # record nothing.
            return to_streaming_response(response)
        if account is not None:
            # レスポンスが名指しする組織で、アカウントを確定する(同じアカウントが
            # 複数の組織に属する場合、ここで初めて区別がつく)。認証ヘッダーを
            # 控えるのは確定後にする。先に控えると、推測が外れていた場合に
            # 別アカウントのトークンで使用量を読んでしまう。
            # Settle the account by the organization the response names - the
            # first point at which one account in several organizations can be
            # told apart. The auth headers are stashed only after that: stashed
            # earlier, a wrong guess would read usage with another account's token.
            account = accounts.confirm(account, header_map, response.headers.get(ORGANIZATION_HEADER))
            tracker = account.tracker
            recovery_probe.capture_auth_headers(header_map, account)
        if is_failover_target and tracker is not None:
            previous_mode = tracker.mode
            new_mode = tracker.observe(snapshot)
            if new_mode is not previous_mode:
                ratio = snapshot.remaining_ratio() or 0.0
                logger.warning(
                    "quota running low (remaining=%.1f%%); switching backend %s -> %s",
                    ratio * 100,
                    previous_mode.value,
                    new_mode.value,
                )
                recovery_probe.start()
            # A 429 usually carries no utilization headers, so the observe()
            # above learned nothing; record the rejection itself, or the
            # proxy stays parked on a backend that refuses every request.
            # But when the same response *does* report the windows, it has
            # already said how much is left - and a rejection while a window
            # still has room is a short-term rate limit, which clears on its
            # own in seconds. Treating that as exhaustion moved traffic off a
            # perfectly healthy Anthropic.
            # 429には通常 使用率ヘッダーが載らず、上のobserve()では何も学べない
            # ため、拒否そのものを記録しないと全リクエストを拒否するバックエンドに
            # 留まり続けてしまう。一方、同じ応答が窓の値を返している場合は残量を
            # 名言しているのであり、窓に余裕がある状態での拒否は数秒で解ける短期
            # レート制限である。これを枯渇として扱うと、健全なAnthropicから
            # トラフィックを逃がしてしまう。
            if response.status_code == 429 and snapshot.remaining_ratio() is None:
                new_mode = tracker.note_anthropic_rate_limited()
                if new_mode is not previous_mode:
                    logger.warning(
                        "anthropic returned 429; switching backend %s -> %s",
                        previous_mode.value,
                        new_mode.value,
                    )
                    recovery_probe.start()
            _save_readings()
        return to_streaming_response(response)

    return app
