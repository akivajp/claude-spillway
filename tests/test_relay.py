"""Tests for what the relay itself must leave alone: headers, cookies, URLs, readings.

中継そのものが変えてはならないもの(ヘッダー・Cookie・URL・観測値)のテスト。
"""

from __future__ import annotations

import asyncio
import gzip
from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from claude_spillway.backends import ProxyBackends
from claude_spillway.config import Settings
from claude_spillway.proxy_app import create_app

_BASE = "http://127.0.0.1:8787"


@pytest.fixture
def settings() -> Settings:
    s = Settings.load(None)
    s.ollama.api_key = "test-ollama-key"
    s.direct_models.extra = ["glm-test"]
    return s


def _client(
    settings: Settings,
    anthropic: Callable[[httpx.Request], httpx.Response],
    ollama: Callable[[httpx.Request], httpx.Response] | None = None,
) -> tuple[httpx.AsyncClient, ProxyBackends, object]:
    """Build the proxy over mock upstreams, and a client that talks to it.

    偽の上流につないだプロキシと、それに話しかけるクライアントを作る。
    """
    backends = ProxyBackends(
        settings,
        anthropic_transport=httpx.MockTransport(anthropic),
        ollama_transport=httpx.MockTransport(ollama or (lambda _: httpx.Response(200, json={}))),
    )
    app = create_app(settings, backends=backends)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=_BASE)
    return client, backends, app


async def test_upstream_cookies_are_not_replayed_to_other_requests(settings: Settings) -> None:
    # 上流のSet-Cookieをプロキシが溜め込むと、別アカウントのリクエストに付いてしまう。
    # A cookie jar in the proxy would attach one account's cookie to another's request.
    seen: list[str | None] = []

    def anthropic(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("cookie"))
        return httpx.Response(200, headers={"set-cookie": "who=first; Path=/"}, json={})

    client, _, _ = _client(settings, anthropic)
    async with client:
        await client.get("/v1/models", headers={"authorization": "Bearer one"})
        client.cookies.clear()
        await client.get("/v1/models", headers={"authorization": "Bearer two"})
    assert seen == [None, None]


async def test_ollama_page_cookie_does_not_reach_other_ollama_requests(settings: Settings) -> None:
    # 設定ページが返すセッションCookieを、APIキーで送るリクエストに混ぜてはならない。
    # The session cookie the settings page sets must not travel with API-key requests.
    seen: list[str | None] = []

    def ollama(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("cookie"))
        return httpx.Response(200, headers={"set-cookie": "__Secure-session=renewed; Path=/; Secure"})

    _, backends, _ = _client(settings, lambda _: httpx.Response(200), ollama)
    await backends.fetch_ollama_usage_page("mine")
    await backends.fetch_ollama_models()
    assert seen == ["__Secure-session=mine", None]


async def test_repeated_headers_survive_in_both_directions(settings: Settings) -> None:
    seen: list[list[str]] = []

    def anthropic(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get_list("anthropic-beta"))
        return httpx.Response(200, headers=[("set-cookie", "a=1"), ("set-cookie", "b=2")], json={})

    client, _, _ = _client(settings, anthropic)
    async with client:
        response = await client.get(
            "/v1/models", headers=[("anthropic-beta", "one"), ("anthropic-beta", "two")]
        )
    assert seen == [["one", "two"]]
    assert response.headers.get_list("set-cookie") == ["a=1", "b=2"]


async def test_non_ascii_header_value_is_relayed(settings: Settings) -> None:
    seen: list[bytes] = []

    def anthropic(request: httpx.Request) -> httpx.Response:
        seen.extend(value for name, value in request.headers.raw if name.lower() == b"x-note")
        return httpx.Response(200, json={})

    client, _, _ = _client(settings, anthropic)
    async with client:
        await client.get("/v1/models", headers=[(b"x-note", "メモ".encode())])
    assert seen == ["メモ".encode()]


async def test_compression_is_not_requested_on_the_clients_behalf(settings: Settings) -> None:
    # 圧縮を求めていないクライアントに、gzipの本文を返してはならない。
    # A client that did not ask for compression must not be handed a gzip body.
    async def compressed() -> AsyncIterator[bytes]:
        yield gzip.compress(b"hi")

    def anthropic(request: httpx.Request) -> httpx.Response:
        if "gzip" in request.headers.get("accept-encoding", ""):
            return httpx.Response(200, headers={"content-encoding": "gzip"}, content=compressed())
        return httpx.Response(200, content=b"hi")

    client, _, _ = _client(settings, anthropic)
    async with client:
        del client.headers["accept-encoding"]
        plain = await client.get("/v1/models")
        asked = await client.get("/v1/models", headers={"accept-encoding": "gzip"})
    assert "content-encoding" not in plain.headers and plain.content == b"hi"
    assert asked.headers["content-encoding"] == "gzip"


@pytest.mark.parametrize("target", ["/v1/files/a%2Fb%3Fc", "/v1/files?beta&q=a%20b+c&e=", "/v1/files"])
async def test_url_reaches_upstream_as_sent(settings: Settings, target: str) -> None:
    seen: list[str] = []

    def anthropic(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path.decode())
        return httpx.Response(200, json={})

    settings.anthropic.base_url = "https://gateway.example/anthropic/"
    client, _, _ = _client(settings, anthropic)
    async with client:
        await client.get(target)
    assert seen == ["/anthropic" + target]


async def test_long_wait_for_a_reply_is_not_cut_at_two_minutes(settings: Settings) -> None:
    # 非ストリーミングの長い応答は、最初の1バイトまで2分を超えることがある。
    # A long non-streaming reply can take over two minutes to its first byte.
    timeouts: list[float] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/messages":
            timeouts.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json={})

    client, _, _ = _client(settings, upstream, upstream)
    async with client:
        await client.post("/v1/messages", json={"model": "claude-sonnet-5"})
        await client.post("/v1/messages", json={"model": "glm-test"})
    assert timeouts == [600.0, 600.0]


@pytest.mark.parametrize("status", [429, 500, 529])
async def test_error_without_quota_headers_keeps_the_last_reading(settings: Settings, status: int) -> None:
    replies = [
        httpx.Response(
            200,
            headers={
                "anthropic-ratelimit-unified-5h-utilization": "0.4",
                "anthropic-ratelimit-unified-5h-reset": "4102444800",
            },
            json={},
        ),
        httpx.Response(status, json={"type": "error"}),
    ]
    client, _, app = _client(settings, lambda _: replies.pop(0))
    async with client:
        for _ in range(2):
            await client.post("/v1/messages", json={"model": "claude-sonnet-5"}, headers={"x-api-key": "k"})
    snapshot = app.state.tracker.last_snapshot
    assert (snapshot.utilization_5h, snapshot.reset_5h) == (0.4, 4102444800.0)


async def test_concurrent_requests_with_a_new_key_of_a_known_organization(settings: Settings) -> None:
    # アカウントUUIDを送らないクライアント(APIキー)が鍵を替え、続けて2件送る場合。
    # A client that sends no account UUID (an API key) changes key, then sends two at once.
    both_arrived = asyncio.Event()
    waiting = 0

    async def anthropic(request: httpx.Request) -> httpx.Response:
        nonlocal waiting
        if request.headers["x-api-key"] == "new":
            waiting += 1
            if waiting == 2:
                both_arrived.set()
            await both_arrived.wait()
        organization = "org-2" if request.headers["x-api-key"] == "other" else "org-1"
        return httpx.Response(200, headers={"anthropic-organization-id": organization}, json={})

    client, _, app = _client(settings, anthropic)

    async def send(key: str) -> int:
        reply = await client.post(
            "/v1/messages", json={"model": "claude-sonnet-5"}, headers={"x-api-key": key}
        )
        return reply.status_code

    async with client:
        assert await send("old") == 200
        assert await send("other") == 200
        assert await asyncio.gather(send("new"), send("new")) == [200, 200]
    assert len(app.state.accounts.accounts) == 2


@pytest.mark.parametrize("origin", ["https://evil.example", "http://127.0.0.1:9999", "null"])
@pytest.mark.parametrize("model", ["glm-test", "claude-sonnet-5"])
async def test_requests_from_other_web_pages_are_refused(settings: Settings, origin: str, model: str) -> None:
    # text/plain のPOSTはプリフライト無しで届くため、開いているだけのページから
    # OllamaのAPIキーの枠を使えてしまう。
    # A text/plain POST needs no preflight, so any open page could spend the Ollama key's quota.
    reached: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        reached.append(request.url.path)
        return httpx.Response(200, json={})

    client, _, _ = _client(settings, upstream, upstream)
    async with client:
        reply = await client.post(
            "/v1/messages",
            content=f'{{"model": "{model}"}}',
            headers={"content-type": "text/plain", "origin": origin},
        )
    assert reply.status_code == 403
    assert reply.json()["error"]["type"] == "permission_error"
    assert reached == []


@pytest.mark.parametrize("origin", [None, _BASE, "chrome-extension://abc"])
async def test_requests_not_from_another_web_page_pass(settings: Settings, origin: str | None) -> None:
    client, _, _ = _client(settings, lambda _: httpx.Response(200, json={}))
    async with client:
        reply = await client.post(
            "/v1/messages",
            json={"model": "claude-sonnet-5"},
            headers={} if origin is None else {"origin": origin},
        )
    assert reply.status_code == 200


# DNSリバインディング: 攻撃者のドメイン名がプロキシを指すと、OriginはHostと一致する。
# DNS rebinding: once the attacker's name points at the proxy, Origin matches Host.
_REBOUND = {"host": "evil.example:8787", "origin": "http://evil.example:8787"}


@pytest.mark.parametrize("model", ["glm-test", "claude-sonnet-5"])
async def test_a_rebound_domain_name_cannot_spend_quota_or_read_the_status(
    settings: Settings, model: str
) -> None:
    reached: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        reached.append(request.url.path)
        return httpx.Response(200, json={})

    client, _, _ = _client(settings, upstream, upstream)
    async with client:
        replies = [await client.post("/v1/messages", json={"model": model}, headers=_REBOUND)]
        # 同じオリジンのGETには Origin が付かない / a same-origin GET has no Origin
        for path in ("/_spillway/status", "/_spillway/", "/_spillway"):
            replies.append(await client.get(path, headers={"host": _REBOUND["host"]}))
    assert reached == []
    for reply in replies:
        assert reply.status_code == 403
        assert reply.json()["error"]["type"] == "permission_error"
        assert "listen.allowed_hosts" in reply.json()["error"]["message"]


async def test_claude_code_can_connect_under_any_name(settings: Settings) -> None:
    client, _, _ = _client(settings, lambda _: httpx.Response(200, json={}))
    async with client:
        reply = await client.post(
            "/v1/messages", json={"model": "claude-sonnet-5"}, headers={"host": "spillway.example.com"}
        )
    assert reply.status_code == 200


@pytest.mark.parametrize(
    "host, status",
    [
        ("127.0.0.1:8787", 200),
        ("[::1]:8787", 200),
        ("LOCALHOST.:8787", 200),
        ("nas", 200),
        ("NAS.local", 200),
        ("host.docker.internal:8787", 200),
        ("nas.tail1234.ts.net", 200),
        ("", 200),
        ("Spillway.example.com.:443", 200),
        ("listen.example.com", 200),
        ("other.example.com", 403),
        ("127.0.0.1.evil.example", 403),
        ("evil-ts.net", 403),
        ("evil.example#.local", 403),
        ("[::1", 403),
    ],
)
async def test_which_host_names_open_the_dashboard(settings: Settings, host: str, status: int) -> None:
    settings.listen.host = "listen.example.com"
    settings.listen.allowed_hosts = ["spillway.example.com:8787"]
    client, _, _ = _client(settings, lambda _: httpx.Response(200))
    async with client:
        # X-Forwarded-Host は根拠にしない / X-Forwarded-Host counts for nothing
        reply = await client.get("/_spillway/", headers={"host": host, "x-forwarded-host": "localhost"})
    assert reply.status_code == status


@pytest.mark.parametrize(
    "error, status, words",
    [
        (httpx.ConnectError("Name or service not known"), 502, "cannot be reached"),
        (httpx.ReadTimeout(""), 504, "did not answer in time"),
    ],
)
@pytest.mark.parametrize("model", ["claude-test", "glm-test"])
async def test_an_unreachable_upstream_is_named_in_the_error(
    settings: Settings, model: str, error: httpx.HTTPError, status: int, words: str
) -> None:
    # 本文の無い500では、ネットワークの障害とプロキシの不具合を区別できない。
    # A bare 500 cannot be told from a bug in the proxy.
    def fail(request: httpx.Request) -> httpx.Response:
        raise error

    client, _, _ = _client(settings, fail, fail)
    async with client:
        response = await client.post("/v1/messages", json={"model": model, "messages": []})
    assert response.status_code == status
    body = response.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == "api_error"
    expected_host = "ollama.com" if model == "glm-test" else "api.anthropic.com"
    assert expected_host in body["error"]["message"]
    assert words in body["error"]["message"]


class _HangingUpstream(httpx.AsyncBaseTransport):
    """An upstream that never answers, and notes when it is called off.

    応答を返さず、取り消されたことを記録する上流。
    """

    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self.called_off = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.reached.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.called_off = True
            raise
        raise AssertionError("unreachable")


async def _send_then_hang_up(app: object, model: str, upstream: _HangingUpstream) -> None:
    """Post a message, then disconnect once it has reached the upstream.

    メッセージを送り、上流に届いたところで切断する。
    """
    body_sent = False

    async def receive() -> dict[str, object]:
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": b'{"model": "%s"}' % model.encode()}
        await upstream.reached.wait()
        return {"type": "http.disconnect"}

    async def send(_: object) -> None:
        pass

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/messages",
        "raw_path": b"/v1/messages",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"127.0.0.1"), (b"x-api-key", b"k")],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 2),
    }
    await asyncio.wait_for(app(scope, receive, send), timeout=5)  # type: ignore[operator]


@pytest.mark.parametrize("model", ["claude-test", "glm-test"])
async def test_a_request_the_client_abandoned_is_called_off_upstream(settings: Settings, model: str) -> None:
    # 応答の開始前にEscで中断しても、上流が枠を使い続けていた。
    # Interrupting before the reply began used to leave the upstream spending quota.
    upstream = _HangingUpstream()
    backends = ProxyBackends(settings, anthropic_transport=upstream, ollama_transport=upstream)
    await _send_then_hang_up(create_app(settings, backends=backends), model, upstream)
    assert upstream.called_off
    assert backends.ollama_stats.direct_requests_failed == 0


async def test_giving_up_on_a_silent_ollama_counts_as_its_failure(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # クライアントの時間切れが先に来ても、無応答のOllamaを失敗と数える。
    # A silent Ollama still counts as failing when the client's timeout comes first.
    monkeypatch.setattr("claude_spillway.backends._ABANDONED_AS_FAILURE_SECONDS", 0.0)
    upstream = _HangingUpstream()
    backends = ProxyBackends(settings, anthropic_transport=upstream, ollama_transport=upstream)
    await _send_then_hang_up(create_app(settings, backends=backends), "glm-test", upstream)
    assert backends.ollama_stats.direct_requests_failed == 1
