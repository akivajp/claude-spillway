"""Tests for what the relay itself must leave alone: headers, cookies, URLs, readings.

中継そのものが変えてはならないもの(ヘッダー・Cookie・URL・観測値)のテスト。
"""

from __future__ import annotations

from collections.abc import Callable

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
