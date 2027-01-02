"""Which machines may use the proxy: ``listen.allowed_networks`` and its enforcement.

The proxy asks nobody for a password, so listening on ``0.0.0.0`` opens it to
the whole LAN. This module narrows that down by where a connection comes from.
Only the two ends of the TCP connection count, never a header such as
``X-Forwarded-For``, which anyone can write.

どの機器からプロキシを使えるか(``listen.allowed_networks``)の判定と、その適用。

プロキシには認証が無いため、``0.0.0.0`` で待ち受けるとLAN全体から使えてしまう。
このモジュールは、接続元によって相手を絞る。見るのはTCP接続の両端のアドレスだけで、
誰でも書ける ``X-Forwarded-For`` などのヘッダーは見ない。
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import shutil
import socket
import struct
import subprocess
import sys
import time
from collections.abc import Iterable
from pathlib import Path

from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger("claude_spillway.networks")

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

#: Names accepted in ``listen.allowed_networks`` besides CIDR ranges.
#: ``listen.allowed_networks`` に、CIDRのほかに書ける名前。
LOOPBACK = "loopback"
TAILSCALE = "tailscale"

#: The ranges Tailscale hands addresses out of.
#: Tailscaleが機器に割り当てるアドレスの範囲。
_TAILSCALE_RANGES: tuple[IPNetwork, ...] = (
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),
)

#: How long the answer to "is this address of ours Tailscale's?" is reused.
#: 「自分のこのアドレスはTailscaleのものか」の答えを使い回す時間(秒)。
_OWNER_TTL_SECONDS = 60.0

#: The same for a "no", which may come from a passing failure of ``tailscale ip``.
#: 答えが「違う」のときに使い回す時間(秒)。``tailscale ip`` の一時的な失敗かもしれない。
_NOT_OWNER_TTL_SECONDS = 5.0

#: How long ``tailscale ip`` may take before the address counts as not Tailscale's.
#: ``tailscale ip`` を待つ上限(秒)。超えたらTailscaleのものではないとみなす。
_TAILSCALE_CLI_TIMEOUT_SECONDS = 3.0

#: ``ioctl`` request that reads a network interface's IPv4 address on Linux.
#: Linuxで、ネットワークインターフェースのIPv4アドレスを読む ``ioctl`` の番号。
_SIOCGIFADDR = 0x8915


def parse_address(text: str | None) -> IPAddress | None:
    """Parse one end of a connection, or ``None`` if it is not an IP address.

    A dual-stack socket reports IPv4 peers as ``::ffff:a.b.c.d``; those come
    back as plain IPv4, so that they match IPv4 ranges.

    接続の片端のアドレスを解釈する。IPアドレスでなければ ``None``。
    IPv4とIPv6の両方を受けるソケットは、IPv4の相手を ``::ffff:a.b.c.d`` と報告する。
    IPv4の範囲と照合できるように、IPv4に直して返す。
    """
    try:
        address = ipaddress.ip_address(text or "")
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def parse_allowed_network(entry: str) -> str | IPNetwork:
    """Turn one ``listen.allowed_networks`` entry into a known name or a network.

    Raises ``ValueError`` on anything else, so a typo stops the proxy at
    startup instead of quietly letting in the wrong machines.

    ``listen.allowed_networks`` の1項目を、決まった名前かネットワークに変換する。
    それ以外は ``ValueError``。書き間違いを黙って受け入れて違う相手を通すことがないよう、
    起動時に止める。
    """
    text = entry.strip().lower()
    if text in (LOOPBACK, TAILSCALE):
        return text
    try:
        return ipaddress.ip_network(text)
    except ValueError as exc:
        raise ValueError(
            f'{entry!r} is not "{LOOPBACK}", "{TAILSCALE}" or a CIDR range such as 192.168.1.0/24 ({exc})'
        ) from None


def _in_tailscale_ranges(address: IPAddress) -> bool:
    return any(address in network for network in _TAILSCALE_RANGES)


def _linux_tailscale_addresses() -> set[IPAddress]:
    """Addresses on this machine's ``tailscale*`` interfaces. Linux only.

    この機械の ``tailscale*`` インターフェースが持つアドレス。Linux専用。
    """
    import fcntl

    found: set[IPAddress] = set()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _, name in socket.if_nameindex():
            if not name.startswith("tailscale"):
                continue
            try:
                reply = fcntl.ioctl(sock.fileno(), _SIOCGIFADDR, struct.pack("256s", name.encode()))
            except OSError:
                # IPv4アドレスを持たない / it has no IPv4 address
                continue
            found.add(ipaddress.IPv4Address(reply[20:24]))
    try:
        lines = Path("/proc/net/if_inet6").read_text(encoding="ascii").splitlines()
    except OSError:
        # IPv6が無効 / IPv6 is off
        lines = []
    for line in lines:
        fields = line.split()
        if fields[-1].startswith("tailscale"):
            found.add(ipaddress.IPv6Address(int(fields[0], 16)))
    return found


def _cli_tailscale_addresses() -> set[IPAddress]:
    """This machine's addresses according to ``tailscale ip``; empty if it cannot say.

    ``tailscale ip`` が答える、この機械のアドレス。答えが得られなければ空。
    """
    command = shutil.which("tailscale")
    if command is None:
        logger.warning("could not find the tailscale command to ask for this machine's addresses")
        return set()
    try:
        result = subprocess.run(
            [command, "ip"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_TAILSCALE_CLI_TIMEOUT_SECONDS,
            check=True,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        logger.warning("could not ask tailscale for this machine's addresses: %s", exc)
        return set()
    return {address for line in result.stdout.split() if (address := parse_address(line)) is not None}


def _is_tailscale_address_of_ours(address: IPAddress) -> bool:
    """Whether Tailscale gave this machine ``address``; ``False`` when it cannot be told.

    この機械の ``address`` がTailscaleから割り当てられたものか。分からなければ ``False``。
    """
    if sys.platform == "linux":
        try:
            if address in _linux_tailscale_addresses():
                return True
        except (OSError, ValueError) as exc:
            logger.warning("could not read the network interfaces: %s", exc)
    # Linux以外と、``tailscaled --tun`` で別の名前を付けたLinuxは、本体に尋ねる。
    # Elsewhere, and on a Linux where ``tailscaled --tun`` picked another name, ask it.
    return address in _cli_tailscale_addresses()


def _source_address_towards(peer: IPAddress) -> IPAddress | None:
    """Which address of ours the system uses to send to ``peer``; ``None`` if it has no route.

    Connecting a UDP socket only looks up the route. Nothing is sent.

    ``peer`` へ送るときにOSが使う、自分側のアドレス。経路が無ければ ``None``。
    UDPソケットの connect は経路を調べるだけで、何も送信しない。
    """
    family = socket.AF_INET if peer.version == 4 else socket.AF_INET6
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.connect((str(peer), 9))
            return parse_address(sock.getsockname()[0])
    except OSError:
        return None


class AllowedNetworks:
    """The machines ``listen.allowed_networks`` lets in.

    ``listen.allowed_networks`` が許可する相手。
    """

    def __init__(self, entries: Iterable[str]) -> None:
        parsed = [parse_allowed_network(entry) for entry in entries]
        self._names = {item for item in parsed if isinstance(item, str)}
        self._networks = [item for item in parsed if not isinstance(item, str)]
        # 自分のアドレス -> (調べ直す時刻, Tailscaleのものか)
        # Address of ours -> (when to look again, whether it is Tailscale's)
        self._owners: dict[IPAddress, tuple[float, bool]] = {}

    def _matches_without_tailscale(self, peer: IPAddress, local: IPAddress | None) -> bool:
        """Everything but ``tailscale``: this machine itself, and the CIDR ranges.

        A program that connects to another address of its own machine, such as
        its 100.x one, has that same address on both ends. The system drops
        packets from outside that claim to come from its own address.

        ``tailscale`` 以外の判定。この機械自身と、CIDRの範囲。
        自分の機械の 100.x などのアドレスへ接続すると、両端が同じアドレスになる。
        自分のアドレスを名乗って外から届いたパケットは、OSが捨てる。
        """
        if LOOPBACK in self._names and (peer.is_loopback or peer == local):
            return True
        return any(peer in network for network in self._networks)

    def accepts_loopback(self, address: str) -> bool:
        """Whether programs on this machine can connect to ``address`` (127.0.0.1 or ::1).

        この機械のプログラムが ``address`` (127.0.0.1 か ::1)に接続できるか。
        """
        loopback = ipaddress.ip_address(address)
        return self._matches_without_tailscale(loopback, loopback)

    async def allows(self, peer_host: str | None, local_host: str | None) -> bool:
        """Whether to serve ``peer_host``, which connected to our ``local_host``.

        ``local_host`` (自分側のアドレス)に接続してきた ``peer_host`` を受け入れるか。
        """
        peer = parse_address(peer_host)
        if peer is None:
            return False
        local = parse_address(local_host)
        if self._matches_without_tailscale(peer, local):
            return True
        return TAILSCALE in self._names and await self._is_via_tailscale(peer, local)

    async def _is_via_tailscale(self, peer: IPAddress, local: IPAddress | None) -> bool:
        """Whether a connection arrived over the tailnet.

        The peer's address is not enough: carriers use 100.64.0.0/10 for CGNAT
        too, so a stranger behind the same carrier can have one. Hence the end
        on our side must be in the ranges as well, and must be an address
        Tailscale gave this machine. When that cannot be told, the answer is no.

        Linux accepts packets for any of its addresses on any interface, so a
        machine on the LAN could send from a made-up 100.x address to our
        Tailscale one. Tailscale's firewall rules drop those, but they can be
        turned off (``--netfilter-mode=off``). So replies to the peer must also
        leave from a Tailscale address: otherwise they go to the LAN.

        ``tailscale serve``, Funnel and reverse proxies run on this machine, so
        they never count as Tailscale here. They connect from 127.0.0.1, or
        from the very address they connect to if that is our 100.x one. That
        is on purpose: Funnel brings in the whole internet.

        接続がtailnetを通ってきたか。

        相手のアドレスだけでは決められない。100.64.0.0/10 は通信事業者のCGNATにも
        使われ、同じ事業者を使う他人も持ちうる。そのため、自分側のアドレスも同じ範囲に
        あり、かつTailscaleがこの機械に割り当てたものであることを条件にする。
        確かめられないときは「違う」とみなす。

        Linuxは、自分のアドレス宛てのパケットならどのインターフェースに届いても受け取る。
        そのため、LANの機器が架空の 100.x を送信元にして、この機械のTailscaleのアドレスに
        送ることができる。通常はTailscaleのファイアウォールの規則が捨てるが、規則は
        無効にもできる(``--netfilter-mode=off``)。そこで、相手への応答がTailscaleの
        アドレスから出ていくことも条件にする。そうでなければ、応答はLANへ出ていく。

        ``tailscale serve``・Funnel・リバースプロキシはこの機械で動くので、ここでは
        Tailscale経由とみなさない。127.0.0.1 から接続してくるか、転送先が自分の 100.x
        なら両端が同じアドレスになる。Funnelはインターネット全体からのアクセスを通すため、
        意図してこうしている。
        """
        if local is None or peer == local:
            return False
        if not (_in_tailscale_ranges(peer) and _in_tailscale_ranges(local)):
            return False
        if not await self._is_ours_from_tailscale(local):
            return False
        source = _source_address_towards(peer)
        # 範囲を先に見て、LANのアドレスのために ``tailscale ip`` を実行しないようにする。
        # The range comes first, so that a LAN address does not cost a ``tailscale ip``.
        if source is None or not _in_tailscale_ranges(source) or not await self._is_ours_from_tailscale(source):
            logger.warning("%s has a Tailscale address, but replies to it would not go through Tailscale", peer)
            return False
        return True

    async def _is_ours_from_tailscale(self, local: IPAddress) -> bool:
        """:func:`_is_tailscale_address_of_ours`, remembered for a while.

        :func:`_is_tailscale_address_of_ours` の答えを、しばらく使い回す。
        """
        cached = self._owners.get(local)
        if cached is not None and time.monotonic() < cached[0]:
            return cached[1]
        # コマンドの実行で中継中の応答を止めないよう、別のスレッドで調べる。
        # In a thread: running a command must not hold up replies being relayed.
        owned = await asyncio.to_thread(_is_tailscale_address_of_ours, local)
        ttl = _OWNER_TTL_SECONDS if owned else _NOT_OWNER_TTL_SECONDS
        self._owners[local] = (time.monotonic() + ttl, owned)
        if not owned:
            logger.warning(
                "%s is in Tailscale's range, but could not be confirmed as this machine's Tailscale "
                "address. If it is, check that the user running the proxy can run `tailscale ip`",
                local,
            )
        return owned


class NetworkFilterMiddleware:
    """Answers machines outside the allowed networks with ``refusal``, on every path.

    Plain ASGI rather than Starlette's ``BaseHTTPMiddleware``, which would
    stand between the relay and a client that disconnects mid-stream.

    許可した範囲の外の相手には、どのパスでも ``refusal`` を返す。
    Starletteの ``BaseHTTPMiddleware`` を使わないのは、ストリーミング中のクライアントの
    切断が中継処理に伝わりにくくなるため。
    """

    def __init__(self, app: ASGIApp, allowed: AllowedNetworks, refusal: ASGIApp) -> None:
        self._app = app
        self._allowed = allowed
        self._refusal = refusal

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # このアプリにWebSocketの経路は無く、HTTP以外は起動・終了の通知だけ。
        # The app has no WebSocket routes; the rest is the startup/shutdown protocol.
        if scope["type"] == "http":
            # uvicornは、server に受けた側のソケットのアドレス(getsockname)を入れる。
            # uvicorn puts our end of the socket (getsockname) in "server".
            peer, local = scope.get("client"), scope.get("server")
            peer_host, local_host = peer[0] if peer else None, local[0] if local else None
            if not await self._allowed.allows(peer_host, local_host):
                logger.warning(
                    "refused a connection from %s to %s (listen.allowed_networks)", peer_host, local_host
                )
                await self._refusal(scope, receive, send)
                return
        await self._app(scope, receive, send)
