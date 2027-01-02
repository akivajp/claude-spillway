"""Thin wrapper that boots the proxy with uvicorn.

uvicornでプロキシサーバーを起動するためのラッパー。
"""

from __future__ import annotations

from pathlib import Path

import uvicorn

from .config import Settings
from .proxy_app import create_app

#: How long a stop waits for replies still being streamed. Without a limit one
#: long reply holds up a restart, and the port is closed to every session until
#: it ends. Well under the 90 seconds after which systemd kills the process,
#: which would lose the last quota readings.
#: 停止のとき、送信中の応答を待つ上限(秒)。上限が無いと、長い応答1つが終わるまで
#: 再起動が進まず、その間ポートが閉じて全セッションが接続できない。systemdが
#: プロセスを強制終了する90秒より十分短くする(強制終了では最後の観測値が失われる)。
_SHUTDOWN_GRACE_SECONDS = 30


def run_server(settings: Settings, config_path: Path | None = None) -> None:
    """Build the ASGI app and serve it on the configured host/port.

    ``config_path`` is where ``settings`` came from; its ``accounts`` section
    is followed while the server runs.

    ASGIアプリを構築し、設定されたホスト・ポートで待ち受ける。
    ``config_path`` は ``settings`` の読み込み元で、稼働中はその ``accounts`` 節の
    変更に追従する。
    """
    app = create_app(settings, config_path=config_path)
    uvicorn.run(
        app,
        host=settings.listen.host,
        port=settings.listen.port,
        log_level=settings.log_level.lower(),
        timeout_graceful_shutdown=_SHUTDOWN_GRACE_SECONDS,
        # 既定(True)では、127.0.0.1 からの接続の相手のアドレスが X-Forwarded-For の
        # 値に置き換わる。listen.allowed_networks はヘッダーではなく実際の相手で判定する。
        # By default, X-Forwarded-For replaces the peer's address on connections
        # from 127.0.0.1. listen.allowed_networks must judge the real peer.
        proxy_headers=False,
    )
