"""Tests for who may connect (listen.allowed_networks) and for access over Tailscale.

接続を受け入れる相手(listen.allowed_networks)と、Tailscale経由の利用のテスト。
"""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from claude_spillway import cli, networks, server
from claude_spillway.backends import ProxyBackends
from claude_spillway.config import ListenConfig, Settings
from claude_spillway.networks import AllowedNetworks, parse_address
from claude_spillway.proxy_app import create_app

_OURS = "100.101.102.103"
_OURS_V6 = "fd7a:115c:a1e0::1"
_PEER = "100.64.0.9"


@pytest.fixture
def tailscale_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend Tailscale gave this machine ``_OURS`` and ``_OURS_V6``.

    この機械に ``_OURS`` と ``_OURS_V6`` がTailscaleから割り当てられていることにする。
    """
    ours = {parse_address(_OURS), parse_address(_OURS_V6)}
    monkeypatch.setattr(networks, "_is_tailscale_address_of_ours", lambda address: address in ours)
    monkeypatch.setattr(
        networks,
        "_source_address_towards",
        lambda peer: parse_address(_OURS if peer.version == 4 else _OURS_V6),
    )


def _client(
    settings: Settings, *, peer: str = "127.0.0.1", local: str = "127.0.0.1", reached: list[str] | None = None
) -> httpx.AsyncClient:
    """A client at ``peer``, connected to our address ``local``, with a fake upstream.

    ``peer`` から自分側のアドレス ``local`` に接続するクライアント。上流は偽物。
    """

    def upstream(request: httpx.Request) -> httpx.Response:
        if reached is not None:
            reached.append(request.url.path)
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(upstream)
    backends = ProxyBackends(settings, anthropic_transport=transport, ollama_transport=transport)
    app = create_app(settings, backends=backends)
    host = f"[{local}]" if ":" in local else local
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(peer, 50000)), base_url=f"http://{host}:8787"
    )


@pytest.mark.parametrize("name", [_OURS, f"[{_OURS_V6}]", "nas", "nas.tail1234.ts.net"])
@pytest.mark.parametrize("allowed", [[], ["loopback", "tailscale"]])
async def test_everything_works_over_tailscale_without_allowed_hosts(
    tailscale_up: None, name: str, allowed: list[str]
) -> None:
    settings = Settings.load(None)
    settings.listen.host = "0.0.0.0"
    settings.listen.allowed_networks = allowed
    host = {"host": f"{name}:8787"}
    async with _client(settings, peer=_PEER, local=_OURS) as client:
        replies = [
            await client.get("/_spillway/", headers=host),
            await client.get("/_spillway/status", headers=host),
            # Claude Code と、Originを付けるブラウザの両方 / Claude Code, and a browser with an Origin
            await client.post("/v1/messages", json={"model": "claude-sonnet-5"}, headers=host),
            await client.post(
                "/v1/messages",
                json={"model": "claude-sonnet-5"},
                headers={**host, "origin": f"http://{name}:8787"},
            ),
        ]
    assert [reply.status_code for reply in replies] == [200] * 4


async def test_only_unknown_domain_names_are_refused_when_listening_everywhere() -> None:
    settings = Settings.load(None)
    settings.listen.host = "0.0.0.0"
    async with _client(settings, peer="192.168.1.20", local="192.168.1.5") as client:
        assert (await client.get("/_spillway/status")).status_code == 200
        reply = await client.get("/_spillway/status", headers={"host": "nas.example.com:8787"})
    assert reply.status_code == 403
    message = reply.json()["error"]["message"]
    assert "nas.example.com" in message and "listen.allowed_hosts" in message


@pytest.mark.parametrize(
    "method, path",
    [
        ("POST", "/v1/messages"),
        ("GET", "/v1/models"),
        ("GET", "/_spillway/status"),
        ("GET", "/_spillway/"),
        ("GET", "/_spillway"),
        ("GET", "/openapi.json"),
        ("OPTIONS", "/v1/messages"),
    ],
)
async def test_every_path_is_closed_to_machines_outside(method: str, path: str) -> None:
    settings = Settings.load(None)
    settings.listen.allowed_networks = ["loopback", "192.168.1.0/24"]
    reached: list[str] = []
    # ヘッダーで別のアドレスを名乗っても通さない / claiming another address in a header is no help
    headers = {"x-forwarded-for": "127.0.0.1", "forwarded": "for=127.0.0.1", "x-real-ip": "127.0.0.1"}
    async with _client(settings, peer="192.168.2.7", local="192.168.2.5", reached=reached) as client:
        reply = await client.request(method, path, headers=headers)
    assert reply.status_code == 403
    assert reply.json()["type"] == "error"
    assert reply.json()["error"]["type"] == "permission_error"
    assert "listen.allowed_networks" in reply.json()["error"]["message"]
    assert reached == []


@pytest.mark.parametrize(
    "entries, peer, local, expected",
    [
        (["loopback"], "127.0.0.1", "127.0.0.1", True),
        (["loopback"], "::1", "::1", True),
        (["loopback"], "::ffff:127.0.0.1", "::ffff:127.0.0.1", True),
        (["loopback"], "192.168.1.9", "192.168.1.5", False),
        (["192.168.1.0/24"], "::ffff:192.168.1.9", "::ffff:192.168.1.5", True),
        (["192.168.1.9"], "192.168.1.9", "192.168.1.5", True),
        (["192.168.1.9"], "192.168.1.8", "192.168.1.5", False),
        (["tailscale"], _PEER, _OURS, True),
        (["tailscale"], f"::ffff:{_PEER}", f"::ffff:{_OURS}", True),
        (["tailscale"], "fd7a:115c:a1e0::9", _OURS_V6, True),
        # tailscale serve・Funnel・リバースプロキシ / tailscale serve, Funnel, reverse proxies
        (["tailscale"], "127.0.0.1", "127.0.0.1", False),
        # 同じものの転送先が自分の 100.x のとき。この機械自身として扱う
        # The same, forwarding to our own 100.x address: counts as this machine itself
        (["tailscale"], _OURS, _OURS, False),
        (["tailscale"], f"::ffff:{_OURS}", _OURS, False),
        (["tailscale"], _OURS_V6, _OURS_V6, False),
        (["loopback"], _OURS, _OURS, True),
        (["loopback"], "192.168.1.5", "192.168.1.5", True),
        (["loopback"], _PEER, _OURS, False),
        # 片端だけがTailscaleの範囲 / only one end is in Tailscale's ranges
        (["tailscale"], _PEER, "192.168.1.5", False),
        (["tailscale"], "192.168.1.9", _OURS, False),
        # 両端とも範囲内だが、自分のアドレスは通信事業者のCGNATのもの
        # Both ends are in range, but ours came from a carrier's CGNAT
        (["tailscale"], _PEER, "100.70.0.1", False),
        (["tailscale"], "100.128.0.1", _OURS, False),
        (["loopback", "tailscale"], None, None, False),
        (["loopback", "tailscale"], "testclient", "testserver", False),
    ],
)
async def test_who_is_allowed(
    tailscale_up: None, entries: list[str], peer: str | None, local: str | None, expected: bool
) -> None:
    assert await AllowedNetworks(entries).allows(peer, local) is expected


@pytest.mark.parametrize("source", ["192.168.1.5", "100.70.0.1", None])
async def test_a_made_up_tailscale_address_on_the_lan_is_refused(
    tailscale_up: None, monkeypatch: pytest.MonkeyPatch, source: str | None
) -> None:
    # 応答がTailscaleではなくLANへ出ていく相手 / replies to this peer would go out to the LAN
    monkeypatch.setattr(networks, "_source_address_towards", lambda _: parse_address(source))
    assert await AllowedNetworks(["tailscale"]).allows(_PEER, _OURS) is False


def test_the_source_address_comes_from_the_routing_table() -> None:
    assert networks._source_address_towards(parse_address("127.0.0.1")) == parse_address("127.0.0.1")


async def test_a_failed_check_is_retried_soon(
    tailscale_up: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    now = 1000.0
    answers = [False, True]
    monkeypatch.setattr(networks.time, "monotonic", lambda: now)
    monkeypatch.setattr(networks, "_is_tailscale_address_of_ours", lambda _: answers.pop(0))
    allowed = AllowedNetworks(["tailscale"])
    assert await allowed.allows(_PEER, _OURS) is False
    assert "tailscale ip" in caplog.text
    now += 1
    assert await allowed.allows(_PEER, _OURS) is False
    now += 5
    assert await allowed.allows(_PEER, _OURS) is True
    # 「そうだ」の答えは長く使い回す / a "yes" is kept for longer
    now += 30
    assert await allowed.allows(_PEER, _OURS) is True


@pytest.mark.parametrize("failure", [OSError("gone"), subprocess.TimeoutExpired("tailscale", 3)])
def test_an_address_that_cannot_be_confirmed_is_not_tailscales(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: Exception
) -> None:
    def fail(*_: object, **__: object) -> None:
        raise failure

    monkeypatch.setattr(networks.sys, "platform", "darwin")
    monkeypatch.setattr(networks.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(networks.subprocess, "run", fail)
    assert networks._is_tailscale_address_of_ours(parse_address(_OURS)) is False
    monkeypatch.setattr(networks.shutil, "which", lambda _: None)
    caplog.clear()
    assert networks._is_tailscale_address_of_ours(parse_address(_OURS)) is False
    assert "could not find the tailscale command" in caplog.text


def test_tailscale_itself_is_asked_where_interfaces_do_not_tell(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(networks.sys, "platform", "darwin")
    monkeypatch.setattr(networks.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(
        networks.subprocess,
        "run",
        lambda *_, **__: subprocess.CompletedProcess([], 0, stdout=f"{_OURS}\n{_OURS_V6}\n"),
    )
    assert networks._is_tailscale_address_of_ours(parse_address(_OURS)) is True
    assert networks._is_tailscale_address_of_ours(parse_address(_OURS_V6)) is True
    assert networks._is_tailscale_address_of_ours(parse_address("100.70.0.1")) is False


@pytest.mark.parametrize(
    "field, entry",
    [
        ("allowed_networks", "tailscal"),
        ("allowed_networks", "192.168.1.5/24"),
        ("allowed_networks", "192.168.1.0/33"),
        ("allowed_networks", ""),
        ("allowed_hosts", "https://spillway.example.com"),
        ("allowed_hosts", "*.example.com"),
        ("allowed_hosts", ""),
    ],
)
def test_a_mistake_in_the_config_stops_the_start(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str, entry: str
) -> None:
    with pytest.raises(ValidationError):
        ListenConfig.model_validate({field: [entry]})
    config = tmp_path / "config.yaml"
    config.write_text(f"listen:\n  {field}: ['{entry}']\n", encoding="utf-8")
    with pytest.raises(SystemExit) as stopped:
        cli._run_serve(_serve_args(config))
    assert stopped.value.code == 2
    assert f"listen.{field}" in capsys.readouterr().out


@pytest.mark.parametrize(
    "command",
    [
        ["models"],
        ["ollama-login"],
        ["account", "list"],
        ["account", "add", "work"],
        ["account", "freeze", "work"],
    ],
)
def test_other_commands_explain_a_mistake_in_the_config_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("listen:\n  allowed_networks: ['192.168.1.5/24']\n", encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["claude-spillway", *command, "-c", str(config)])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 2
    assert "listen.allowed_networks" in capsys.readouterr().out


@pytest.mark.parametrize(
    "host, entries, warned",
    [
        ("0.0.0.0", "[]", None),
        ("0.0.0.0", "[loopback, tailscale]", None),
        ("0.0.0.0", "[127.0.0.0/8]", None),
        ("0.0.0.0", "[tailscale]", "127.0.0.1"),
        ("0.0.0.0", "[192.168.1.0/24]", "127.0.0.1"),
        # 片方だけの許可は、待ち受けるほうで判定する / allowing one of the two: what we listen on decides
        ("0.0.0.0", "['::1']", "127.0.0.1"),
        ("::", "['::1']", None),
        ("::", "[127.0.0.1]", "::1"),
    ],
)
def test_leaving_out_loopback_is_warned_about(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    host: str,
    entries: str,
    warned: str | None,
) -> None:
    monkeypatch.setattr(server, "run_server", lambda *_, **__: None)
    config = tmp_path / "config.yaml"
    config.write_text(f"listen:\n  host: '{host}'\n  allowed_networks: {entries}\n", encoding="utf-8")
    cli._run_serve(_serve_args(config))
    warning = capsys.readouterr().out.partition("warning: listen.allowed")[2]
    assert (warned in warning) if warned else warning == ""


def test_uvicorn_does_not_take_the_peer_from_a_header(monkeypatch: pytest.MonkeyPatch) -> None:
    options: dict[str, object] = {}
    monkeypatch.setattr(server.uvicorn, "run", lambda _, **kwargs: options.update(kwargs))
    server.run_server(Settings.load(None))
    assert options["proxy_headers"] is False


def _serve_args(config: Path) -> argparse.Namespace:
    return cli._build_arg_parser().parse_args(["serve", "-c", str(config)])
