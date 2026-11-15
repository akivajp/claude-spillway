"""Made-up status data, and an app that serves the dashboard on top of it.

For seeing what the dashboard and the TUI look like - and for taking the
screenshots in the README - without a running proxy, real accounts or real
quota. Nothing here relays anything: the app answers the dashboard and the
status endpoint, and nothing else.

作りもののステータスと、その上でダッシュボードを配信するアプリ。
稼働中のプロキシ・実際のアカウント・実際のquota無しで、ダッシュボードとTUIの
見た目を確かめる(およびREADMEのスクリーンショットを撮る)ためのもの。
ここでは何も中継しない。アプリが応えるのはダッシュボードとステータスAPIだけである。
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .i18n import negotiate_language
from .proxy_app import render_dashboard

#: When the demo "proxy" pretends to have started, relative to now (seconds).
#: デモの「プロキシ」が起動したことにする時刻(現在からの秒数)。
_UPTIME_SECONDS = 3 * 3600 + 27 * 60


def _anthropic(
    now: float,
    *,
    used_5h: float,
    reset_5h_in: float,
    used_7d: float,
    reset_7d_in: float,
    used_fable: float,
    observed_ago: float,
    fable_observed_ago: float,
    source: str,
) -> dict[str, Any]:
    """Build one account's Anthropic reading in the status endpoint's shape.

    ステータスAPIと同じ形で、1アカウントぶんのAnthropicの観測値を作る。
    """
    return {
        "utilization_5h": used_5h,
        "utilization_7d": used_7d,
        "requests_remaining_ratio": None,
        "tokens_remaining_ratio": None,
        "remaining_ratio": 1.0 - max(used_5h, used_7d),
        "observed_at": now - observed_ago,
        "reset_5h": now + reset_5h_in,
        "reset_7d": now + reset_7d_in,
        "source": source,
        # Fableだけの週次枠は、週次窓と同じ時刻にリセットされる。
        # The Fable-only weekly allowance resets together with the weekly window.
        "utilization_7d_fable": used_fable,
        "reset_7d_fable": now + reset_7d_in,
        "observed_at_7d_fable": now - fable_observed_ago,
    }


def demo_status(now: float | None = None) -> dict[str, Any]:
    """Return a status payload with invented numbers, shaped like the real one.

    The scene: two Claude accounts share the proxy. ``personal`` has room in
    its windows but has spent most of its Fable allowance; ``team`` has nearly
    used up its 5-hour window and is being served by Ollama Cloud until that
    window resets. Times are relative to ``now``, so the countdowns move.

    実物と同じ形で、作りものの数値を入れたステータスを返す。
    場面設定: 2つのClaudeアカウントが同じプロキシを使っている。``personal`` は窓に
    余裕があるが、Fableの枠の大半を使っている。``team`` は5時間窓をほぼ使い切り、
    その窓がリセットされるまでOllama Cloudが応答している。時刻は ``now`` からの
    相対値なので、カウントダウンは動く。
    """
    now = time.time() if now is None else now
    hour, day = 3600.0, 86400.0
    personal = _anthropic(
        now,
        used_5h=0.38,
        reset_5h_in=2 * hour + 41 * 60,
        used_7d=0.46,
        reset_7d_in=3 * day + 5 * hour,
        used_fable=0.83,
        observed_ago=12,
        fable_observed_ago=95,
        source="usage_api",
    )
    team = _anthropic(
        now,
        used_5h=0.94,
        reset_5h_in=47 * 60,
        used_7d=0.31,
        reset_7d_in=5 * day + 11 * hour,
        used_fable=0.12,
        observed_ago=41,
        fable_observed_ago=26 * 60,
        source="usage_api",
    )
    accounts = [
        {
            "id": "11111111-aaaa-4aaa-8aaa-111111111111:org-personal",
            "label": "personal",
            "name": "personal",
            "account_uuid": "11111111-aaaa-4aaa-8aaa-111111111111",
            "organization_id": "aaaaaaaa-0000-4000-8000-000000000001",
            "mode": "anthropic",
            "reason": "anthropic_recovered",
            "last_switch_at": now - 2 * hour,
            "last_request_at": now - 12,
            "anthropic": personal,
        },
        {
            "id": "22222222-bbbb-4bbb-8bbb-222222222222:org-team",
            "label": "team",
            "name": "team",
            "account_uuid": "22222222-bbbb-4bbb-8bbb-222222222222",
            "organization_id": "bbbbbbbb-0000-4000-8000-000000000002",
            "mode": "fallback",
            "reason": "anthropic_low",
            "last_switch_at": now - 9 * 60,
            "last_request_at": now - 41,
            "anthropic": team,
        },
    ]
    return {
        # 最上位の値は、直近に使われたアカウント(personal)のもの。
        # The top-level values are those of the most recently used account.
        "mode": "anthropic",
        "reason": "anthropic_recovered",
        "policy": "anthropic_first",
        "uptime_seconds": _UPTIME_SECONDS,
        "last_switch_at": now - 2 * hour,
        "thresholds": {"fallback_pct": 10.0, "recovery_pct": 20.0},
        "anthropic": personal,
        "accounts": accounts,
        "ollama": {
            "available": True,
            "unavailable_reason": None,
            "session_utilization": 0.27,
            "weekly_utilization": 0.41,
            "remaining_ratio": 0.59,
            "observed_at": now - 33,
            "estimated_session_reset": None,
            "estimated_weekly_reset": None,
            "session_reset": now + 3 * hour + 12 * 60,
            "weekly_reset": now + 4 * day + 2 * hour,
            "usage_problem": None,
            "session_expires": now + 61 * day,
            "weekly_models": [
                {"name": "deepseek-v4.1-flash", "request_count": 1342},
                {"name": "glm-5.3", "request_count": 211},
                {"name": "kimi-k3", "request_count": 58},
            ],
            "requests_sent": 128,
            "requests_failed": 2,
            "consecutive_failures": 0,
            "last_request_at": now - 41,
            "last_status_code": 200,
            "last_error": None,
        },
        "direct_models": {
            "enabled": True,
            "models": ["deepseek-v4.1-flash", "glm-5.3", "kimi-k3"],
            "discovered_at": now - 40 * 60,
            "requests_sent": 6,
            "requests_failed": 0,
        },
    }


def create_demo_app() -> FastAPI:
    """Build an app that serves the dashboard over :func:`demo_status`.

    It has no route but the dashboard and the status endpoint, so pointing
    Claude Code at it by mistake fails at once instead of half-working.

    :func:`demo_status` の上でダッシュボードを配信するアプリを作る。
    ルートはダッシュボードとステータスAPIだけなので、誤ってClaude Codeを向けても、
    中途半端に動かず即座に失敗する。
    """
    app = FastAPI(title="claude-spillway demo")

    @app.get("/_spillway/status")
    async def status() -> JSONResponse:
        return JSONResponse(demo_status())

    @app.get("/", include_in_schema=False)
    @app.get("/_spillway", include_in_schema=False)
    @app.get("/_spillway/", include_in_schema=False)
    async def dashboard(request: Request) -> HTMLResponse:
        language = negotiate_language(request.headers.get("accept-language"))
        return HTMLResponse(
            render_dashboard(language),
            headers={"Cache-Control": "no-store", "Vary": "Accept-Language"},
        )

    return app
