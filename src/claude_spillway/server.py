"""Thin wrapper that boots the proxy with uvicorn.

uvicornでプロキシサーバーを起動するためのラッパー。
"""

from __future__ import annotations

from pathlib import Path

import uvicorn

from .config import Settings
from .proxy_app import create_app


def run_server(settings: Settings, config_path: Path | None = None) -> None:
    """Build the ASGI app and serve it on the configured host/port.

    ``config_path`` is where ``settings`` came from; its ``accounts`` section
    is followed while the server runs.

    ASGIアプリを構築し、設定されたホスト・ポートで待ち受ける。
    ``config_path`` は ``settings`` の読み込み元で、稼働中はその ``accounts`` 節の
    変更に追従する。
    """
    app = create_app(settings, config_path=config_path)
    uvicorn.run(app, host=settings.listen.host, port=settings.listen.port, log_level=settings.log_level.lower())
