"""HTTP forwarding to Anthropic and Ollama Cloud.

Anthropic / Ollama Cloud への実際のHTTP転送を担当するモジュール。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, MutableMapping
from dataclasses import dataclass
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import Request
from fastapi.responses import StreamingResponse

from .config import Settings
from .quota import QuotaSnapshot, parse_quota_headers

# Hop-by-hop headers that must be dropped when relaying a response verbatim.
# content-length is always dropped as well because the body may be rewritten
# (e.g. the model name), so the downstream ASGI server recomputes it.
#
# レスポンスをそのまま転送する際に落とすべきホップバイホップ系ヘッダー。
# content-length は本文を書き換える(モデル名変更等)可能性があるため常に落とし、
# 下流のASGIサーバーに再計算させる。
_HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}


#: Endpoint Claude Code reads for its own ``/usage`` command. Consumes no quota.
#: Claude Codeが ``/usage`` で参照しているエンドポイント。quotaを消費しない。
OAUTH_USAGE_PATH = "/api/oauth/usage"

#: Beta opt-in the usage endpoint requires alongside the OAuth bearer token.
#: 使用量エンドポイントがOAuthのBearerトークンと併せて要求するbeta指定。
OAUTH_BETA_HEADER = "oauth-2025-04-20"

#: Ollama Cloud's account usage endpoint. Undocumented, but it takes the same
#: API key as inference and reading it is not itself counted as a request.
#: Ollama Cloudのアカウント使用量エンドポイント。ドキュメント化されていないが、
#: 推論と同じAPIキーで叩け、読み取り自体はリクエスト数に計上されない。
OLLAMA_USAGE_PATH = "/api/usage"

#: Ollama's native model listing. This is not part of the Anthropic-compatible
#: shim, so it is unaffected by the hang described in ollama/ollama#13949, and
#: like the usage endpoint it is a plain read that is not counted as a request.
#: Ollamaのネイティブなモデル一覧エンドポイント。Anthropic互換シムの一部では
#: ないため ollama/ollama#13949 のハングとは無関係であり、使用量エンドポイントと
#: 同様にリクエスト数へ計上されない単なる読み取りである。
OLLAMA_TAGS_PATH = "/api/tags"

#: The ollama.com settings page (its Usage tab), which renders the session and
#: weekly utilization together with exact reset times. Needs a browser session.
#: ollama.comの設定ページ(Usageタブ)。セッション窓・週次窓の使用率と正確な
#: リセット時刻がサーバー側で描画される。ブラウザのログインセッションが必要。
OLLAMA_USAGE_PAGE_PATH = "/settings"

#: Name of the session cookie ollama.com issues on sign-in.
#: ollama.comがログイン時に発行するセッションCookieの名前。
OLLAMA_SESSION_COOKIE_NAME = "__Secure-session"


#: Timeouts for relayed requests. The read timeout matches the ten minutes the
#: Anthropic SDK allows: a long non-streaming reply sends nothing until it is
#: complete, and Ollama models can pause for minutes between chunks. The
#: proxy's own reads (quota, model list) keep the clients' shorter default.
#: 中継するリクエストのタイムアウト。読み取りはAnthropic SDKの既定と同じ10分にする。
#: 長い非ストリーミングの応答は完成するまで何も届かず、Ollamaのモデルは断片の間で
#: 数分止まることがあるため。プロキシ自身の読み取り(quota・モデル一覧)は、
#: クライアントの短い既定値のまま使う。
_RELAY_TIMEOUT = httpx.Timeout(120.0, read=600.0)

#: A client that gives up on Ollama after waiting this long counts as a failure
#: of Ollama. Claude Code's own timeout can run out before the read timeout
#: above, so a hung Ollama would otherwise never be counted. Giving up sooner is
#: taken as the user pressing Esc, which says nothing about Ollama.
#: Ollamaの応答をこの秒数以上待った末にクライアントが諦めた場合は、Ollamaの失敗と
#: 数える。Claude Code側の時間切れが上の読み取りタイムアウトより先に来ることが
#: あり、数えないと無応答のOllamaを検知できないため。それより早い切断は利用者が
#: Escを押したものとみなす(Ollamaの調子とは関係が無い)。
_ABANDONED_AS_FAILURE_SECONDS = 120.0


class ClientGoneError(Exception):
    """The client hung up before the upstream started to answer.

    上流が応答を始める前に、クライアントが接続を切った。
    """


async def _wait_for_disconnect(receive: Callable[[], Awaitable[MutableMapping[str, Any]]]) -> None:
    """Return once the client has disconnected (its body must be read already).

    クライアントが切断したら戻る(本文は読み終えていること)。
    """
    while (await receive())["type"] != "http.disconnect":
        pass


async def _send_while_connected(
    client: httpx.AsyncClient, upstream_request: httpx.Request, request: Request
) -> httpx.Response:
    """Send ``upstream_request``, giving up if the client hangs up meanwhile.

    Once a reply has started, the streaming response notices a disconnect by
    itself. Before that nothing watches the client, and an interrupted request
    would go on using quota for a reply nobody reads.

    ``upstream_request`` を送る。応答を待つ間にクライアントが切断したら取りやめる。
    応答が始まった後の切断はストリーミング応答が自分で検知する。始まる前は誰も
    クライアントを見ていないため、中断されたリクエストが、誰も読まない応答のために
    枠を使い続けてしまう。

    Raises:
        ClientGoneError: The client disconnected first. / 先にクライアントが切断した。
    """
    sending = asyncio.ensure_future(client.send(upstream_request, stream=True))
    watching = asyncio.ensure_future(_wait_for_disconnect(request.receive))
    delivered = False
    try:
        await asyncio.wait({sending, watching}, return_when=asyncio.FIRST_COMPLETED)
        if not sending.done():
            raise ClientGoneError
        response = sending.result()
        delivered = True
        return response
    finally:
        watching.cancel()
        if not delivered:
            sending.cancel()
        results = await asyncio.gather(sending, watching, return_exceptions=True)
        if not delivered and isinstance(results[0], httpx.Response):
            # 取り消しと入れ違いに応答が届いていた。接続を返しておく。
            # The reply arrived just as it was being called off; free the connection.
            await results[0].aclose()


def _filter_headers(raw_headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    """Drop the headers that must not be relayed, keeping the rest as received.

    Works on the raw pairs, so repeated headers (``set-cookie``,
    ``anthropic-beta``) and non-ASCII values come through unchanged.

    転送してはならないヘッダーを除き、残りを受け取ったまま返す。
    生の組のまま扱うので、同名で複数あるヘッダー(``set-cookie`` や
    ``anthropic-beta``)も、ASCII以外の値も変わらずに通る。
    """
    return [
        (name, value)
        for name, value in raw_headers
        if name.decode("latin-1").lower() not in _HOP_BY_HOP_HEADERS
    ]


def _relayed_request_headers(request: Request) -> list[tuple[bytes, bytes]]:
    """Headers to send upstream for a relayed request.

    httpx would add an ``accept-encoding`` of its own when the client sent
    none, and the client would then be handed a compressed body it never asked
    for. Say ``identity`` in that case.

    中継するリクエストで上流へ送るヘッダーを返す。
    クライアントが ``accept-encoding`` を送っていないとhttpxが独自に付け足し、
    求めていない圧縮された本文がクライアントへ返ってしまう。その場合は
    ``identity`` を明示する。
    """
    headers = _filter_headers(request.headers.raw)
    if "accept-encoding" not in request.headers:
        headers.append((b"accept-encoding", b"identity"))
    return headers


def _upstream_url(client: httpx.AsyncClient, request: Request) -> httpx.URL:
    """Put the request's path and query, exactly as sent, under the client's base URL.

    The decoded path cannot be used: it turns ``%2F`` and ``%3F`` into real
    separators, which changes what the URL means.

    リクエストのパスとクエリを、送られてきたままの形でベースURLの下に付ける。
    デコード済みのパスは使えない。``%2F`` や ``%3F`` が本物の区切り文字になり、
    URLの意味が変わってしまうため。
    """
    raw_path = request.scope.get("raw_path") or quote(request.scope["path"]).encode("ascii")
    query = request.scope.get("query_string", b"")
    target = client.base_url.raw_path.rstrip(b"/") + raw_path + (b"?" + query if query else b"")
    # 生のままの非ASCIIバイトはURLに入れられないので、%表記にする。
    # Raw non-ASCII bytes cannot go into a URL; percent-encode them.
    return client.base_url.copy_with(raw_path=quote(target, safe=bytes(range(0x21, 0x7F))).encode("ascii"))


def _no_cookies() -> CookieJar:
    """A cookie jar that never stores anything.

    The clients are shared by every account, so a cookie one response sets must
    not be attached to the requests that follow. Cookies are the client's
    business; ``set-cookie`` is simply relayed.

    何も保存しないCookieの入れ物を返す。
    HTTPクライアントは全アカウントで共有しているため、ある応答が設定したCookieを
    以後のリクエストに付けてはならない。Cookieの管理はClaude Code側の役割であり、
    ``set-cookie`` はそのまま中継するだけにする。
    """
    return CookieJar(policy=DefaultCookiePolicy(allowed_domains=[]))


@dataclass
class OllamaStats:
    """Self-tracked counters standing in for an Ollama quota API.

    Ollama Cloud has no official quota API (as of 2026-09), so this proxy
    tracks the outcome of the requests it relayed instead.

    Ollama Cloud側は公式のquota取得APIが存在しない(2026-09時点)ため、
    このプロキシが中継したリクエストの成否をセルフトラッキングして代用する。
    """

    requests_sent: int = 0
    requests_failed: int = 0
    last_request_at: float | None = None
    last_status_code: int | None = None
    last_error: str | None = None
    #: Failures since the last success. Drives the reverse failover back to
    #: Anthropic when a busy Ollama model starts refusing traffic.
    #: 直近の成功以降に連続した失敗数。Ollama側のモデルが混雑して捌けなくなった
    #: 際に、Anthropicへ戻す逆フェイルオーバーの判断に使う。
    consecutive_failures: int = 0
    #: Requests routed to Ollama by model name rather than by quota. Counted
    #: apart from the rest because they are not evidence about quota: the user
    #: asked for that model, so their failures must not drag the quota-driven
    #: mode - or the reverse failover - along with them.
    #: quotaではなくモデル名によってOllamaへ送られたリクエスト。quotaに関する
    #: 情報ではないため別枠で数える。ユーザーがそのモデルを名指ししたのであり、
    #: その失敗がquota駆動のモードや逆フェイルオーバーを巻き込んではならない。
    direct_requests_sent: int = 0
    direct_requests_failed: int = 0

    def record_success(self, status_code: int, *, direct: bool = False) -> None:
        self.last_status_code = status_code
        self.last_request_at = time.time()
        self.last_error = None
        if direct:
            self.direct_requests_sent += 1
            return
        self.requests_sent += 1
        self.consecutive_failures = 0

    def record_failure(self, error: str, *, direct: bool = False) -> None:
        self.last_request_at = time.time()
        self.last_error = error
        if direct:
            self.direct_requests_sent += 1
            self.direct_requests_failed += 1
            return
        self.requests_sent += 1
        self.requests_failed += 1
        self.consecutive_failures += 1


class ProxyBackends:
    """Holds the HTTP clients for both Anthropic and Ollama Cloud.

    AnthropicとOllama Cloud双方へのHTTPクライアントをまとめて保持するクラス。
    """

    def __init__(
        self,
        settings: Settings,
        anthropic_transport: httpx.AsyncBaseTransport | None = None,
        ollama_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        # The transports are injectable so tests can swap in httpx.MockTransport.
        # トランスポートを差し替え可能にして、テストから httpx.MockTransport を注入できるようにしている。
        self._settings = settings
        self.ollama_stats = OllamaStats()
        self._anthropic_client = httpx.AsyncClient(
            base_url=settings.anthropic.base_url,
            timeout=120.0,
            cookies=_no_cookies(),
            transport=anthropic_transport,
        )
        self._ollama_client = httpx.AsyncClient(
            base_url=settings.ollama.base_url,
            timeout=120.0,
            cookies=_no_cookies(),
            transport=ollama_transport,
        )

    async def aclose(self) -> None:
        await self._anthropic_client.aclose()
        await self._ollama_client.aclose()

    async def forward_to_anthropic(
        self, request: Request, body: bytes
    ) -> tuple[httpx.Response, QuotaSnapshot | None]:
        """Relay the request to Anthropic unchanged.

        The auth header (x-api-key, or the OAuth bearer token) is simply
        passed through from Claude Code, so this proxy never holds any
        Anthropic credentials of its own.

        リクエストをそのままAnthropicへ転送する。
        認証ヘッダー(x-api-keyまたはOAuthのBearerトークン)はClaude Codeが
        送ってきたものをそのまま横流しするだけなので、このプロキシ自体は
        Anthropicの認証情報を一切保持しない。
        """
        upstream_request = self._anthropic_client.build_request(
            method=request.method,
            url=_upstream_url(self._anthropic_client, request),
            headers=_relayed_request_headers(request),
            content=body,
            timeout=_RELAY_TIMEOUT,
        )
        response = await _send_while_connected(self._anthropic_client, upstream_request, request)
        snapshot = parse_quota_headers(response.headers)
        return response, snapshot

    async def fetch_oauth_usage(self, authorization: str) -> httpx.Response:
        """Read the account's quota from the OAuth usage endpoint.

        This is the endpoint Claude Code itself reads for ``/usage``. It is a
        plain read whose response carries no rate-limit headers, so unlike
        :meth:`probe_anthropic` it consumes no quota at all. It is not part of
        the published API, so callers must treat any non-200 as "no data".

        OAuthの使用量エンドポイントからアカウントのquotaを読み取る。
        Claude Code自身が ``/usage`` で参照しているものと同じ。単なる読み取りで
        レスポンスにレート制限ヘッダーが付かない = :meth:`probe_anthropic` と
        違いquotaを一切消費しない。公開APIではないため、呼び出し側は200以外を
        「データなし」として扱うこと。
        """
        return await self._anthropic_client.get(
            OAUTH_USAGE_PATH,
            headers={
                "authorization": authorization,
                "anthropic-beta": OAUTH_BETA_HEADER,
                "accept": "application/json",
            },
        )

    async def fetch_ollama_usage(self) -> httpx.Response:
        """Read the Ollama Cloud account's session and weekly usage.

        Ollama publishes no quota API, but its own dashboard reads this
        endpoint and it accepts the same API key as inference. Reading it does
        not count as a request, so it is safe to poll.

        Ollama Cloudアカウントのセッション窓・週次窓の使用状況を読み取る。
        Ollamaは公式のquota APIを公開していないが、自身のダッシュボードが参照して
        いるこのエンドポイントは推論と同じAPIキーで叩ける。読み取りはリクエスト数に
        計上されないため、定期的に叩いても問題ない。
        """
        return await self._ollama_client.get(
            OLLAMA_USAGE_PATH,
            headers={
                "authorization": f"Bearer {self._settings.ollama.api_key}",
                "accept": "application/json",
            },
        )

    async def fetch_ollama_models(self) -> httpx.Response:
        """Read the list of models Ollama Cloud currently serves.

        Used to decide which model names must be routed to Ollama instead of
        being relayed to Anthropic, where they could only ever 404.

        Ollama Cloudが現在提供しているモデルの一覧を読み取る。
        どのモデル名をAnthropicへ中継せずOllamaへ回すべきかの判断に使う
        (Anthropicへ送っても404にしかならないため)。
        """
        return await self._ollama_client.get(
            OLLAMA_TAGS_PATH,
            headers={
                "authorization": f"Bearer {self._settings.ollama.api_key}",
                "accept": "application/json",
            },
        )

    async def fetch_ollama_usage_page(self, session_cookie: str) -> httpx.Response:
        """Fetch the ollama.com settings page with the given session cookie.

        Redirects are deliberately not followed: an expired session answers with
        a redirect to the sign-in page, and the caller needs to see that rather
        than the sign-in page's 200.

        指定のセッションCookieを付けてollama.comの設定ページを取得する。
        リダイレクトはあえて追わない。セッションが失効しているとサインイン
        ページへのリダイレクトが返るため、呼び出し側はサインインページの200では
        なく、そのリダイレクト自体を見て判断する必要がある。
        """
        cookie = session_cookie.strip()
        # 「名前=値」の形で貼り付けられた場合も受け付ける。
        # Also accept the cookie pasted as "name=value".
        prefix = OLLAMA_SESSION_COOKIE_NAME + "="
        cookie = cookie.removeprefix(prefix)
        return await self._ollama_client.get(
            OLLAMA_USAGE_PAGE_PATH,
            headers={
                "cookie": f"{OLLAMA_SESSION_COOKIE_NAME}={cookie}",
                "accept": "text/html",
            },
            follow_redirects=False,
        )

    async def probe_anthropic(self, headers: dict[str, str], payload: dict[str, Any]) -> httpx.Response:
        """Send the lightweight recovery-check request to Anthropic while in fallback.

        Costs a small amount of quota, so it is only used when
        :meth:`fetch_oauth_usage` is unavailable.

        フォールバック中に、回復確認のための軽量リクエストをAnthropicへ送る。
        わずかにquotaを消費するため、:meth:`fetch_oauth_usage` が使えない場合の
        フォールバックとしてのみ使用する。
        """
        return await self._anthropic_client.post("/v1/messages", headers=headers, json=payload)

    async def forward_to_ollama(
        self,
        request: Request,
        body: bytes,
        rewritten_model: str | None,
        *,
        direct: bool = False,
    ) -> httpx.Response:
        """Relay ``POST /v1/messages`` — and only that — to Ollama Cloud.

        Because of a known compatibility bug (ollama/ollama#13949: hitting an
        unsupported endpoint hangs and affects subsequent requests), callers
        must never use this method for anything but ``/v1/messages``.

        ``POST /v1/messages`` のみをOllama Cloudへ転送する。
        既知の互換性バグ(ollama/ollama#13949: 未対応エンドポイントを叩くと
        ハングして後続リクエストにも影響する)を踏まえ、呼び出し側で
        必ずこのメソッドを ``/v1/messages`` 以外には使わないこと。
        """
        payload = body
        if rewritten_model is not None:
            data = json.loads(body)
            data["model"] = rewritten_model
            payload = json.dumps(data).encode("utf-8")

        # Ollama Cloud's Anthropic-compatible endpoint rejects x-api-key and
        # only accepts Authorization: Bearer (ollama/ollama#16922).
        # Ollama CloudのAnthropic互換エンドポイントは x-api-key を受け付けず、
        # Authorization: Bearer のみ有効(ollama/ollama#16922)。
        headers = [
            (name, value)
            for name, value in _relayed_request_headers(request)
            if name.lower() not in (b"x-api-key", b"authorization")
        ]
        headers.append((b"authorization", f"Bearer {self._settings.ollama.api_key}".encode()))

        upstream_request = self._ollama_client.build_request(
            method=request.method,
            url=_upstream_url(self._ollama_client, request),
            headers=headers,
            content=payload,
            timeout=_RELAY_TIMEOUT,
        )
        started_at = time.monotonic()
        try:
            response = await _send_while_connected(self._ollama_client, upstream_request, request)
        except ClientGoneError:
            waited = time.monotonic() - started_at
            if waited >= _ABANDONED_AS_FAILURE_SECONDS:
                self.ollama_stats.record_failure(f"no answer in {waited:.0f} seconds", direct=direct)
            raise
        except httpx.HTTPError as exc:
            self.ollama_stats.record_failure(str(exc), direct=direct)
            raise
        if response.status_code >= 400:
            self.ollama_stats.record_failure(f"HTTP {response.status_code}", direct=direct)
        else:
            self.ollama_stats.record_success(response.status_code, direct=direct)
        return response


async def _stream_response_body(response: httpx.Response) -> AsyncIterator[bytes]:
    # A real network response is a lazy stream, but some transports
    # (httpx.MockTransport as used in the tests, for one) read the response
    # eagerly and leave is_stream_consumed=True. In that case aiter_raw()
    # would raise StreamConsumed, so the already-read content is yielded as-is.
    #
    # 実ネットワーク越しの応答は遅延ストリームだが、一部のトランスポート
    # (テストで使う httpx.MockTransport 等)は応答をその場で全読み込みして
    # is_stream_consumed=True にしてしまう。その場合は aiter_raw() が
    # StreamConsumed を送出するため、既に読み込み済みの内容をそのまま返す。
    if response.is_stream_consumed:
        yield response.content
    else:
        async for chunk in response.aiter_raw():
            yield chunk
    await response.aclose()


def to_streaming_response(response: httpx.Response) -> StreamingResponse:
    """Convert an httpx response into a FastAPI response, still streaming.

    Claude Code relies on SSE streaming, so the body is passed downstream
    chunk by chunk instead of being buffered in full.

    httpxのレスポンスをストリーミングしたままFastAPIのレスポンスへ変換する。
    Claude CodeはSSEでのストリーミング応答を使うため、全文をバッファせず
    そのままチャンク単位で下流に流す。
    """
    relayed = StreamingResponse(_stream_response_body(response), status_code=response.status_code)
    # 辞書を経由すると同名のヘッダーが1つに潰れるため、生の組のまま渡す。
    # Going through a dict would collapse repeated headers, so set the raw pairs.
    relayed.raw_headers = [(name.lower(), value) for name, value in _filter_headers(response.headers.raw)]
    return relayed
