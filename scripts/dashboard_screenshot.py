"""Capture the dashboard and the TUI for the README, one image per language.

By default the images are taken from the demo data (``claude_spillway.demo``),
so they never show a real account, organization or quota:

    uv run --extra login python scripts/dashboard_screenshot.py

Pass ``--url`` to capture the dashboard of a running proxy instead (the TUI
image is then drawn from that proxy's status too).

README用に、ダッシュボードとTUIを言語ごとに撮影するスクリプト。
既定ではデモ用のデータ(``claude_spillway.demo``)から撮るので、実際のアカウント・
組織・quotaが写り込むことはない。``--url`` を渡すと、稼働中プロキシのダッシュボードを
撮る(TUIの画像も、そのプロキシのステータスから描く)。
"""

from __future__ import annotations

import argparse
import socket
import threading
import time
from pathlib import Path

import httpx
import uvicorn
from playwright.sync_api import Browser, sync_playwright
from rich.console import Console
from rich.terminal_theme import MONOKAI

from claude_spillway import i18n
from claude_spillway.demo import create_demo_app
from claude_spillway.monitor import _build_renderable

#: 言語コードと、ブラウザに名乗らせるロケール。
#: Language code -> the locale the browser announces.
_LOCALES = {"en": "en-US", "ja": "ja-JP"}

#: Page the TUI is laid out on before it is photographed. The text is plain
#: HTML in a monospace font, so each character takes its natural width - what
#: matters is that a full-width character is exactly two half-width ones wide,
#: or the table borders drift apart around Japanese text. DejaVu Sans Mono is
#: 0.602em per character; the Japanese face is scaled so its 1em glyphs come
#: out at twice that.
#: 撮影の前にTUIを組むページ。文字は等幅フォントの素のHTMLなので、各文字は
#: フォント本来の幅を取る。肝心なのは、全角文字が半角ちょうど2つぶんの幅になること
#: である(そうでないと、日本語のまわりで表の罫線がずれる)。DejaVu Sans Mono は
#: 1文字0.602emなので、日本語の書体は、1emの字形がその2倍になるよう拡大する。
_TUI_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><style>
@font-face {{ font-family: tui; src: local("DejaVu Sans Mono"); }}
@font-face {{ font-family: tui; font-weight: bold; src: local("DejaVu Sans Mono Bold"); }}
@font-face {{
  font-family: tui; src: local("Noto Sans CJK JP");
  unicode-range: U+3000-30FF, U+3400-9FFF, U+FF00-FFEF; size-adjust: 120.4%;
}}
@font-face {{
  font-family: tui; font-weight: bold; src: local("Noto Sans CJK JP Bold");
  unicode-range: U+3000-30FF, U+3400-9FFF, U+FF00-FFEF; size-adjust: 120.4%;
}}
body {{ margin: 0; background: #ffffff; }}
#terminal {{
  display: inline-block; background: #272822; color: #f8f8f2;
  padding: 18px 20px; border-radius: 8px;
}}
pre {{ margin: 0; font-family: tui, monospace; font-size: 15px; line-height: 1.17; }}
a {{ color: #66d9ef !important; text-decoration: none; }}
{stylesheet}
</style></head>
<body><div id="terminal"><pre><code style="font-family:inherit">{code}</code></pre></div></body></html>
"""

#: TUIを描く端末の桁数。
#: Width, in columns, of the terminal the TUI is drawn on.
_TUI_COLUMNS = 96


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Capture docs/images/{dashboard,monitor}-<lang>.png, from the demo data by default."
    )
    parser.add_argument(
        "--url",
        default=None,
        help="dashboard URL of a running proxy to capture instead of the demo data",
    )
    parser.add_argument("--out-dir", type=Path, default=Path("docs/images"), help="output directory")
    parser.add_argument("--langs", nargs="+", default=list(_LOCALES), choices=list(_LOCALES), help="languages")
    parser.add_argument("--width", type=int, default=1060, help="viewport width in CSS pixels")
    parser.add_argument("--scale", type=float, default=1.0, help="device scale factor")
    parser.add_argument("--channel", default="chrome", help="browser channel (chrome / msedge / chromium)")
    return parser.parse_args()


def _start_demo() -> tuple[str, uvicorn.Server]:
    """Serve the demo app on a free local port, in a background thread.

    デモ用アプリを、空いているローカルのポートでバックグラウンドのスレッドから配信する。
    """
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(create_demo_app(), host="127.0.0.1", port=port, log_level="warning")
    )
    threading.Thread(target=server.run, daemon=True).start()
    # 起動を待つ(最長5秒) / wait for it to come up (5 s at most)
    deadline = time.time() + 5
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}/_spillway/", server


def _capture_dashboard(browser: Browser, url: str, lang: str, out: Path, width: int, scale: float) -> None:
    """Take a full-page screenshot of the dashboard in one language.

    ダッシュボードを1言語ぶん、ページ全体のスクリーンショットとして撮る。
    """
    # 新しいコンテキストごとに保存済みの言語選択(localStorage)は空なので、
    # 表示言語は Accept-Language で決まる。
    # Each fresh context has no saved language choice in localStorage,
    # so Accept-Language decides the display language.
    context = browser.new_context(
        locale=_LOCALES[lang],
        viewport={"width": width, "height": 400},
        device_scale_factor=scale,
        extra_http_headers={"Accept-Language": _LOCALES[lang]},
    )
    page = context.new_page()
    page.goto(url, wait_until="networkidle")
    # 最初のステータス取得が終わり、カードが表示されるまで待つ。
    # Wait for the first status poll to fill in and reveal the cards.
    page.wait_for_selector("#grid:not([hidden])")
    page.screenshot(path=str(out), full_page=True)
    context.close()


def _capture_monitor(browser: Browser, status_url: str, lang: str, out: Path, scale: float) -> None:
    """Draw the TUI from the status payload and save it as an image.

    The TUI is rendered by rich into SVG, and the SVG is then photographed in
    the browser: a PNG shows the same thing to every reader, whereas an SVG's
    text depends on the fonts each viewer happens to have, which misaligns the
    table borders around Japanese text.

    ステータスの内容からTUIを描き、画像として保存する。
    TUIはrichでSVGに描き、そのSVGをブラウザで撮影する。PNGならどの読者にも同じものが
    見えるが、SVGの文字は見る側が持つフォントに依存し、日本語まわりで表の罫線が
    ずれるためである。
    """
    data = httpx.get(status_url, timeout=5.0).json()
    i18n.set_language(lang)
    try:
        console = Console(record=True, width=_TUI_COLUMNS, file=open("/dev/null", "w"))  # noqa: SIM115
        console.print(
            _build_renderable(
                data,
                "http://127.0.0.1:8787/_spillway/status",
                "http://127.0.0.1:8787/_spillway/",
                None,
            )
        )
        # 暗い背景でも色が沈まない配色で書き出す(既定の配色は明るい背景向け)。
        # Export with a palette that stays legible on a dark background; the
        # default one is meant for a light background.
        html = console.export_html(theme=MONOKAI, inline_styles=True, code_format=_TUI_PAGE)
    finally:
        i18n.set_language(None)
    context = browser.new_context(locale=_LOCALES[lang], device_scale_factor=scale)
    page = context.new_page()
    page.set_content(html, wait_until="networkidle")
    page.locator("#terminal").screenshot(path=str(out))
    context.close()


def main() -> None:
    """Capture the dashboard and the TUI, one image each per language.

    ダッシュボードとTUIを、言語ごとに1枚ずつ撮る。
    """
    args = _parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    server: uvicorn.Server | None = None
    url = args.url
    if url is None:
        url, server = _start_demo()
    status_url = url.rstrip("/") + "/status"
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                channel=None if args.channel == "chromium" else args.channel, headless=True
            )
            for lang in args.langs:
                dashboard = args.out_dir / f"dashboard-{lang}.png"
                _capture_dashboard(browser, url, lang, dashboard, args.width, args.scale)
                print(f"wrote {dashboard}")
                monitor = args.out_dir / f"monitor-{lang}.png"
                _capture_monitor(browser, status_url, lang, monitor, args.scale)
                print(f"wrote {monitor}")
            browser.close()
    finally:
        if server is not None:
            server.should_exit = True


if __name__ == "__main__":
    main()
