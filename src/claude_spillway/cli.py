"""``claude-spillway`` command line entry point. / ``claude-spillway`` コマンドラインエントリーポイント。"""

from __future__ import annotations

import argparse
import fnmatch
import json
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path

from pydantic import ValidationError
from rich.console import Console
from rich.logging import RichHandler

from .config import Settings, resolve_config_path
from .i18n import t

# login.py は Playwright を読み込まない(実行時に遅延 import する)ため、定数の参照は安全。
# login.py imports Playwright lazily, so pulling a constant from it here is safe.
from .login import BROWSER_CHANNELS
from .networks import AllowedNetworks

console = Console()


def _build_arg_parser() -> argparse.ArgumentParser:
    # All help text goes through the message catalog so that the CLI speaks
    # English by default and Japanese only under a Japanese locale.
    # ヘルプ文言はすべてメッセージカタログ経由にして、既定は英語、
    # 日本語ロケールのときだけ日本語になるようにしている。
    parser = argparse.ArgumentParser(
        prog="claude-spillway",
        description=t("cli.description"),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {version('claude-spillway')}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    serve = subparsers.add_parser("serve", help=t("cli.serve.help"))
    serve.add_argument("-c", "--config", type=Path, default=None, help=t("cli.serve.config"))
    serve.add_argument("--host", type=str, default=None, help=t("cli.serve.host"))
    serve.add_argument("--port", type=int, default=None, help=t("cli.serve.port"))
    serve.add_argument(
        "--fallback-threshold-pct",
        type=float,
        default=None,
        help=t("cli.serve.fallback_threshold"),
    )
    serve.add_argument(
        "--recovery-threshold-pct",
        type=float,
        default=None,
        help=t("cli.serve.recovery_threshold"),
    )
    serve.add_argument("--log-level", type=str, default=None, help=t("cli.serve.log_level"))

    models = subparsers.add_parser("models", help=t("cli.models.help"))
    models.add_argument("-c", "--config", type=Path, default=None, help=t("cli.models.config"))
    models.add_argument(
        "--sync-picker", action="store_true", help=t("cli.models.sync_picker")
    )
    models.add_argument("--pick", action="store_true", help=t("cli.models.pick"))
    models.add_argument(
        "--include", action="append", default=None, metavar="PATTERN", help=t("cli.models.include")
    )
    models.add_argument(
        "--exclude", action="append", default=None, metavar="PATTERN", help=t("cli.models.exclude")
    )
    models.add_argument("--settings", type=Path, default=None, help=t("cli.models.settings"))
    models.add_argument("--dry-run", action="store_true", help=t("cli.models.dry_run"))

    monitor = subparsers.add_parser("monitor", help=t("cli.monitor.help"))
    monitor.add_argument("--host", type=str, default="127.0.0.1", help=t("cli.monitor.host"))
    monitor.add_argument("--port", type=int, default=8787, help=t("cli.monitor.port"))
    monitor.add_argument("--interval", type=float, default=1.0, help=t("cli.monitor.interval"))

    # 作りもののデータでダッシュボードを配信する。何も中継しない。
    # Serves the dashboard over made-up data; relays nothing.
    demo = subparsers.add_parser("demo", help=t("cli.demo.help"))
    demo.add_argument("--host", type=str, default="127.0.0.1", help=t("cli.demo.host"))
    demo.add_argument("--port", type=int, default=8788, help=t("cli.demo.port"))

    login = subparsers.add_parser("ollama-login", help=t("cli.login.help"))
    login.add_argument("-c", "--config", type=Path, default=None, help=t("cli.login.config"))
    login.add_argument("--headed", action="store_true", help=t("cli.login.headed"))
    login.add_argument("--timeout", type=float, default=600.0, help=t("cli.login.timeout"))
    login.add_argument(
        "--channel", choices=BROWSER_CHANNELS, default="chrome", help=t("cli.login.channel")
    )
    login.add_argument("--profile-dir", type=Path, default=None, help=t("cli.login.profile_dir"))
    login.add_argument("--session-file", type=Path, default=None, help=t("cli.login.session_file"))

    # 複数のClaudeアカウントの使い分け。実際に切り替えるのは起動ラッパー
    # (claude-spillway-launch)で、ここはその判断の確認と、ディレクトリ単位の固定を扱う。
    # Using several Claude accounts. The switching itself is done by the
    # launcher (claude-spillway-launch); this shows what it would decide and
    # manages the per-directory pins.
    account = subparsers.add_parser("account", help=t("cli.account.help"))
    account_commands = account.add_subparsers(dest="account_command", required=True)
    account_list = account_commands.add_parser("list", help=t("cli.account.list.help"))
    account_list.add_argument("-c", "--config", type=Path, default=None, help=t("cli.login.config"))
    account_list.add_argument("--path", type=Path, default=None, help=t("cli.account.path"))
    account_pin = account_commands.add_parser("pin", help=t("cli.account.pin.help"))
    account_pin.add_argument("name", help=t("cli.account.pin.name"))
    account_pin.add_argument("-c", "--config", type=Path, default=None, help=t("cli.login.config"))
    account_pin.add_argument("--path", type=Path, default=None, help=t("cli.account.path"))
    account_pin.add_argument("--once", action="store_true", help=t("cli.account.pin.once"))
    # ``append`` も受け付ける(どちらの語でも思い出せるように)。
    # ``append`` is accepted too, whichever word comes to mind.
    account_add = account_commands.add_parser("add", aliases=["append"], help=t("cli.account.add.help"))
    account_add.add_argument("name", help=t("cli.account.add.name"))
    account_add.add_argument("config_dir", nargs="?", type=Path, default=None, help=t("cli.account.add.config_dir"))
    account_add.add_argument("-c", "--config", type=Path, default=None, help=t("cli.login.config"))
    account_add.add_argument("--no-share", action="store_true", help=t("cli.account.add.no_share"))
    account_add.add_argument("--no-login", action="store_true", help=t("cli.account.add.no_login"))
    account_unpin = account_commands.add_parser("unpin", help=t("cli.account.unpin.help"))
    account_unpin.add_argument("--path", type=Path, default=None, help=t("cli.account.path"))
    # 一時的に使わないアカウントの凍結と、その解除。設定とサインインは残す。
    # Setting an account aside for a while, and bringing it back; the profile
    # and its sign-in are kept.
    account_freeze = account_commands.add_parser("freeze", help=t("cli.account.freeze.help"))
    account_freeze.add_argument("name", help=t("cli.account.pin.name"))
    account_freeze.add_argument("-c", "--config", type=Path, default=None, help=t("cli.login.config"))
    account_unfreeze = account_commands.add_parser("unfreeze", help=t("cli.account.unfreeze.help"))
    account_unfreeze.add_argument("name", help=t("cli.account.pin.name"))
    account_unfreeze.add_argument("-c", "--config", type=Path, default=None, help=t("cli.login.config"))

    return parser


def _apply_overrides(settings: Settings, args: argparse.Namespace) -> Settings:
    # CLI flags win over the YAML config file.
    # コマンドラインの指定は設定ファイルより優先される。
    data = settings.model_dump()
    if args.host is not None:
        data["listen"]["host"] = args.host
    if args.port is not None:
        data["listen"]["port"] = args.port
    if args.fallback_threshold_pct is not None:
        data["quota"]["fallback_threshold_pct"] = args.fallback_threshold_pct
    if args.recovery_threshold_pct is not None:
        data["quota"]["recovery_threshold_pct"] = args.recovery_threshold_pct
    if args.log_level is not None:
        data["log_level"] = args.log_level
    return Settings.model_validate(data)


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=level,
        format="%(name)s: %(message)s",
        datefmt="[%X]",
        handlers=[RichHandler(console=console, rich_tracebacks=True)],
    )


def _run_serve(args: argparse.Namespace) -> None:
    # Without --config, fall back to $CLAUDE_SPILLWAY_CONFIG and then the
    # per-user config directory, so a service unit can just run "serve".
    # --config 未指定時は $CLAUDE_SPILLWAY_CONFIG → ユーザー設定ディレクトリ の順に
    # 探索する。これによりサービス定義側は "serve" だけで済む。
    config_path = resolve_config_path(args.config)
    if config_path is not None and not config_path.exists():
        # Only reachable for an explicit --config: warn instead of silently
        # falling back to the defaults, which would hide a typo.
        # ここに来るのは --config 明示指定時のみ。黙ってデフォルトに倒すと
        # パスの打ち間違いに気づけないため警告する。
        console.print(f"[yellow]{t('cli.warn.config_missing', path=config_path)}[/yellow]")

    # Banner text: make "specified but missing" visibly different from "loaded".
    # バナー表示: 「指定されたが存在しない」と「読み込んだ」を見た目で区別する。
    if config_path is None:
        config_display = t("cli.config.none")
    elif config_path.exists():
        config_display = str(config_path)
    else:
        config_display = f"{config_path} {t('cli.config.none')}"

    with _config_mistakes_explained(config_display):
        settings = _apply_overrides(Settings.load(config_path), args)
    _setup_logging(settings.log_level)

    # The startup banner only prints field names and values, so it stays
    # identical in every locale.
    # 起動時バナーは項目名と値だけなので、どのロケールでも表示は共通。
    console.rule("[bold cyan]claude-spillway[/bold cyan]")
    console.print(f"config         : {config_display}")
    console.print(f"listen         : {settings.listen.host}:{settings.listen.port}")
    if settings.listen.allowed_networks:
        console.print(f"allowed from   : {', '.join(settings.listen.allowed_networks)}")
    console.print(
        f"dashboard      : http://{settings.listen.host}:{settings.listen.port}/_spillway/"
    )
    console.print(f"anthropic      : {settings.anthropic.base_url}")
    console.print(f"ollama         : {settings.ollama.base_url}")
    console.print(
        f"thresholds     : fallback<{settings.quota.fallback_threshold_pct}% / "
        f"recovery>={settings.quota.recovery_threshold_pct}%"
    )
    console.print(f"probe interval : {settings.quota.probe_interval_seconds}s")
    if not settings.ollama.api_key:
        console.print(f"[yellow]{t('cli.warn.no_ollama_key')}[/yellow]")
    allowed_networks = settings.listen.allowed_networks
    # IPv6のアドレスで待ち受けると、127.0.0.1 ではつながらない。
    # Listening on an IPv6 address leaves 127.0.0.1 out.
    loopback = "::1" if ":" in settings.listen.host else "127.0.0.1"
    if allowed_networks and not AllowedNetworks(allowed_networks).accepts_loopback(loopback):
        console.print(f"[yellow]{t('cli.warn.no_loopback', address=loopback)}[/yellow]")

    from .server import run_server

    run_server(settings, config_path=config_path)


@contextmanager
def _config_mistakes_explained(config_display: str) -> Iterator[None]:
    """Exit with code 2, naming the wrong fields, if the config fails validation inside.

    Without this the reason is buried under a traceback.

    中で設定の検証に失敗したら、誤りのある項目と理由を示して終了コード2で終わる。
    これが無いと、理由がトレースバックに埋もれる。
    """
    try:
        yield
    except ValidationError as exc:
        console.print(f"[red]{t('cli.error.config_invalid', path=config_display)}[/red]")
        for error in exc.errors():
            field = ".".join(str(part) for part in error["loc"])
            console.print(f"  {field}: {error['msg']}", markup=False, highlight=False)
        sys.exit(2)


def _read_settings(config_path: Path | None) -> Settings:
    """``Settings.load`` for the subcommands, explaining mistakes in the config.

    サブコマンド用の ``Settings.load``。設定に誤りがあれば説明して終わる。
    """
    with _config_mistakes_explained(str(config_path or t("cli.config.none"))):
        return Settings.load(config_path)


def _load_settings(config_path: Path | None) -> Settings:
    """Resolve and load the config file, warning about an explicit path that is missing.

    設定ファイルを解決して読み込む。明示指定されたパスが存在しない場合は警告する。
    """
    resolved = resolve_config_path(config_path)
    if resolved is not None and not resolved.exists():
        console.print(f"[yellow]{t('cli.warn.config_missing', path=resolved)}[/yellow]")
    return _read_settings(resolved)


def _fetch_ollama_models(settings: Settings) -> list[str] | None:
    """Read the Ollama Cloud model listing, printing why and returning ``None`` on failure.

    Ollama Cloudのモデル一覧を取得する。失敗時は理由を表示して ``None`` を返す。
    """
    import httpx

    from .backends import OLLAMA_TAGS_PATH
    from .models import parse_ollama_models

    if not settings.ollama.api_key:
        console.print(f"[red]{t('cli.models.error.no_key')}[/red]")
        return None
    url = f"{settings.ollama.base_url.rstrip('/')}{OLLAMA_TAGS_PATH}"
    try:
        response = httpx.get(
            url,
            headers={
                "authorization": f"Bearer {settings.ollama.api_key}",
                "accept": "application/json",
            },
            timeout=30.0,
        )
    except httpx.HTTPError as exc:
        console.print(f"[red]{t('cli.models.error.request', error=exc)}[/red]")
        return None
    if response.status_code != 200:
        console.print(f"[red]{t('cli.models.error.status', status=response.status_code)}[/red]")
        return None
    names = parse_ollama_models(response.json())
    if not names:
        console.print(f"[red]{t('cli.models.error.empty')}[/red]")
        return None
    return names


def _split_patterns(values: list[str] | None) -> list[str] | None:
    """Flatten repeated and comma-separated pattern flags. ``None`` means "not given".

    繰り返し指定とカンマ区切りの両方を1つのパターンリストへ畳む。
    ``None`` は「指定なし」を意味し、そのまま返す(設定ファイル側を上書きしない)。
    """
    if values is None:
        return None
    patterns: list[str] = []
    for value in values:
        patterns.extend(part for part in (p.strip() for p in value.split(",")) if part)
    return patterns


def toggle_picks(selected: set[int], tokens: list[str], total: int) -> bool:
    """Apply one round of toggle input, mutating ``selected``.

    Numbers toggle the corresponding row (1-based, as printed); ``a`` selects
    everything, ``n`` clears it. Tokens are applied in order and an
    unintelligible one returns ``False`` with the changes made so far kept,
    matching the warning the caller prints.

    選択リストのトグル入力を1回分適用する(``selected`` は直接書き換わる)。
    番号は表示どおりの1始まりで対応する行をトグルし、``a`` は全選択、``n`` は
    全解除。トークンは順に適用され、解釈できないものに当たった時点でそれまでの
    変更を保持したまま ``False`` を返す(呼び出し側の警告文言と対応させている)。
    """
    for token in tokens:
        lowered = token.lower()
        if lowered == "a":
            selected.update(range(total))
            continue
        if lowered == "n":
            selected.clear()
            continue
        try:
            index = int(token) - 1
        except ValueError:
            return False
        if not 0 <= index < total:
            return False
        if index in selected:
            selected.discard(index)
        else:
            selected.add(index)
    return True


def _interactively_pick_models(
    names: list[str],
    *,
    preselected: set[str],
    use_cloud_suffix: bool,
) -> list[str] | None:
    """Let the user toggle rows by number. Returns the chosen bases, ``None`` when aborted.

    行番号のトグルでユーザーに登録対象を選ばせる。中止なら ``None``。
    """
    from rich.table import Table

    from .models import cloud_model_name, normalize_model_name

    if not sys.stdin.isatty():
        console.print(f"[red]{t('cli.models.pick.no_tty')}[/red]")
        raise SystemExit(1)
    selected = {i for i, name in enumerate(names) if normalize_model_name(name) in preselected}

    def render() -> None:
        table = Table(title=t("cli.models.pick.title"))
        table.add_column("#", justify="right", style="dim")
        table.add_column("")
        table.add_column(t("cli.models.col.model"), style="cyan", no_wrap=True)
        for i, base in enumerate(names):
            display = cloud_model_name(base) if use_cloud_suffix else base
            mark = "[green]\u2714[/green]" if i in selected else "[dim]-[/dim]"
            table.add_row(str(i + 1), mark, display)
        console.print(table)

    console.print(t("cli.models.pick.howto"))
    while True:
        console.clear()
        render()
        answer = console.input("[bold]>[/bold] ").strip()
        tokens = answer.split()
        if not tokens:
            return [names[i] for i in sorted(selected)]
        if tokens[0].lower() == "q":
            return None
        if not toggle_picks(selected, tokens, len(names)):
            console.print(f"[yellow]{t('cli.models.pick.invalid', text=answer)}[/yellow]")


def _run_models(args: argparse.Namespace) -> None:
    """Show the Ollama Cloud models, and optionally register them with Claude Code.

    Ollama Cloudのモデルを一覧表示し、必要に応じてClaude Codeへ登録する。
    """
    from rich.table import Table

    from .models import (
        SETTINGS_PICKER_KEY,
        cloud_model_name,
        read_settings,
        registered_picker_models,
        select_picker_models,
        sync_model_picker,
    )

    settings = _load_settings(args.config)
    picker = settings.direct_models.picker
    if args.settings is not None:
        # コマンドラインの指定は設定ファイルより優先される(serveと同じ方針)。
        # The command line wins over the config file, as it does for serve.
        picker = picker.model_copy(update={"settings_path": str(args.settings)})
    include = _split_patterns(args.include)
    if include is not None:
        picker = picker.model_copy(update={"include": include})
    exclude = _split_patterns(args.exclude)
    if exclude is not None:
        picker = picker.model_copy(update={"exclude": exclude})

    names = _fetch_ollama_models(settings)
    if names is None:
        raise SystemExit(1)

    if args.pick:
        # 選択の初期値は「現在 settings.json の modelPicker に登録済みのもの」。
        # このツールは状態ファイルを持たない設計なので、settings.json 自身が
        # 記憶領域。繰り返し実行しても前回の選好が維持される。
        # The rows already in the settings file's modelPicker seed the
        # selection: this tool holds no state file, so settings.json itself is
        # the memory, and re-running keeps the previous choice.
        preselected: set[str] = set()
        try:
            preselected = registered_picker_models(
                read_settings(Path(picker.settings_path).expanduser())
            )
        except (OSError, ValueError):
            pass
        picked = _interactively_pick_models(
            names, preselected=preselected, use_cloud_suffix=picker.use_cloud_suffix
        )
        if picked is None:
            console.print(f"[yellow]{t('cli.models.pick.cancelled')}[/yellow]")
            raise SystemExit(0)
        # 対話で選んだ集合がそのまま対象になる。include/exclude のフィルタは
        # バイパスする(選択自体がフィルタであり、重ねると「選んだのに書かれない」
        # となる)。overrides や extended_context はパターン指定のまま有効。
        # What was picked is exactly what gets a row, so the include/exclude
        # filters are bypassed - stacking them would write less than was picked.
        # Pattern-based overrides and extended_context stay in effect.
        picker = picker.model_copy(update={"include": [], "exclude": []})
        sync_models = picked
    else:
        sync_models = names

    selected = set(select_picker_models(sync_models, picker))
    table = Table(title=t("cli.models.table.title"))
    table.add_column(t("cli.models.col.model"), style="cyan", no_wrap=True)
    table.add_column(t("cli.models.col.discovered"), style="dim", no_wrap=True)
    table.add_column(t("cli.models.col.picker"), justify="center")
    table.add_column(t("cli.models.col.behaves_as"), style="dim", no_wrap=True)
    for base in names:
        model = cloud_model_name(base) if picker.use_cloud_suffix else base
        override = next(
            (rule for rule in picker.overrides if fnmatch.fnmatch(base, rule.match)), None
        )
        behaves_as = override.behaves_as if override and override.behaves_as else picker.behaves_as
        included = base in selected
        table.add_row(
            model,
            base,
            f"[green]{t('cli.models.picker.included')}[/green]"
            if included
            else f"[dim]{t('cli.models.picker.excluded')}[/dim]",
            behaves_as if included else "",
        )
    console.print(table)

    direct = settings.direct_models.enabled
    console.print(
        f"[green]{t('cli.models.direct.on')}[/green]"
        if direct
        else f"[yellow]{t('cli.models.direct.off')}[/yellow]"
    )

    if not args.sync_picker:
        console.print(f"[dim]{t('cli.models.picker.hint')}[/dim]")
        return

    if args.pick and not selected:
        console.print(f"[yellow]{t('cli.models.pick.empty')}[/yellow]")
        raise SystemExit(0)

    # 空のまま書き込むと /model からOllamaの行が消えるだけなので、警告して止める。
    # Writing an empty list would merely strip every Ollama row from /model, so
    # warn and stop rather than doing it silently.
    if not selected:
        console.print(f"[yellow]{t('cli.models.picker.empty')}[/yellow]")
        raise SystemExit(1)

    # 既存のsettings.jsonが壊れている/読めない場合に、生のトレースバックではなく
    # どのファイルで何が起きたかを出す。書き込み先がユーザーの設定ファイルであり、
    # 原因の分からない失敗はそのまま手作業での調査になるため。
    # Report which file failed and why rather than a raw traceback: the target
    # is the user's own settings file, and an unexplained failure there turns
    # straight into manual investigation.
    try:
        path, options, backup = sync_model_picker(sync_models, picker, dry_run=args.dry_run)
    except (OSError, ValueError, TypeError) as exc:
        target = Path(picker.settings_path).expanduser()
        console.print(f"[red]{t('cli.models.error.settings', path=target, error=exc)}[/red]")
        raise SystemExit(1) from exc
    if args.dry_run:
        console.print(f"[yellow]{t('cli.models.picker.dry_run', path=path)}[/yellow]")
        console.print_json(json.dumps({SETTINGS_PICKER_KEY: {"options": options}}))
        return
    console.print(
        t("cli.models.picker.written", count=len(options), setting=SETTINGS_PICKER_KEY, path=path)
    )
    if backup is not None:
        console.print(f"[dim]{t('cli.models.picker.backup', path=backup)}[/dim]")
    console.print(t("cli.models.picker.next"))


def _run_monitor(args: argparse.Namespace) -> None:
    from .monitor import run_monitor

    run_monitor(host=args.host, port=args.port, interval=args.interval)


def _run_demo(args: argparse.Namespace) -> None:
    """``claude-spillway demo``: serve the dashboard over made-up data.

    ``claude-spillway demo``: 作りもののデータでダッシュボードを配信する。
    """
    import uvicorn

    from .demo import create_demo_app

    url = f"http://{args.host}:{args.port}/_spillway/"
    console.print(t("cli.demo.started", url=url, port=args.port))
    uvicorn.run(create_demo_app(), host=args.host, port=args.port, log_level="warning")


def _run_ollama_login(args: argparse.Namespace) -> None:
    # Playwright は任意依存のため、このサブコマンドを使うときだけ読み込む。
    # Playwright is optional, so the login module is imported only on demand.
    from .login import default_profile_dir, run_ollama_login

    settings = _load_settings(args.config)
    code = run_ollama_login(
        settings,
        profile_dir=(args.profile_dir or default_profile_dir()).expanduser(),
        session_file=(args.session_file or settings.ollama.session_file_path()).expanduser(),
        channel=args.channel,
        headed=args.headed,
        timeout=args.timeout,
    )
    raise SystemExit(code)


def _fmt_headroom(ratio: float | None) -> str:
    """Render a remaining ratio as a percentage, or ``-`` when unknown.

    残量の比率を百分率で表示する。不明なら ``-``。
    """
    return "-" if ratio is None else f"{ratio * 100:.0f}%"


def _run_account_add(args: argparse.Namespace) -> None:
    """``claude-spillway account add``: create a profile, register it, sign in.

    The sign-in itself is Claude Code's: this only starts ``claude auth login``
    with ``CLAUDE_CONFIG_DIR`` pointing at the new profile, so the token is
    written there by Claude Code and never passes through this tool.

    ``claude-spillway account add``: プロファイルを作り、設定に登録し、サインインする。
    サインインそのものはClaude Codeが行う。ここでは ``CLAUDE_CONFIG_DIR`` を新しい
    プロファイルに向けて ``claude auth login`` を起動するだけで、トークンは
    Claude Codeがそこへ書き込み、このツールを経由しない。
    """
    import os
    import shutil
    import subprocess

    from . import profiles
    from .config import CONFIG_FILE_NAME, user_config_dir

    name: str = args.name
    if not profiles.valid_account_name(name):
        console.print(f"[red]{t('cli.account.add.bad_name', name=name)}[/red]")
        raise SystemExit(2)

    # 設定ファイルが無ければ、OS標準の場所に新しく作る。
    # Without a config file, a new one is started in the OS-standard place.
    config_path = resolve_config_path(args.config) or (user_config_dir() / CONFIG_FILE_NAME)
    settings = _read_settings(config_path)
    existing = settings.accounts.profiles

    profile_dir = (
        args.config_dir or Path(profiles.DEFAULT_PROFILES_ROOT) / name
    ).expanduser().resolve()
    main_dir = profiles.expand_dir(
        existing[0].config_dir if existing else profiles.DEFAULT_MAIN_CONFIG_DIR
    ).resolve()

    if any(profile.name == name for profile in existing):
        console.print(f"[red]{t('cli.account.add.exists', name=name)}[/red]")
        raise SystemExit(2)
    for profile in existing:
        if profiles.expand_dir(profile.config_dir).resolve() == profile_dir:
            console.print(
                f"[red]{t('cli.account.add.dir_in_use', path=profile_dir, name=profile.name)}[/red]"
            )
            raise SystemExit(2)

    entries: list[tuple[str, str]] = []
    if not existing and profile_dir != main_dir:
        # 初めての登録: いま使っているアカウント(Claude Codeの既定の設定
        # ディレクトリ)を先頭に書く。先頭が優先されるプロファイルになる。
        # First registration: the account already in use (Claude Code's default
        # config directory) goes first, which makes it the preferred profile.
        if name == profiles.DEFAULT_MAIN_NAME:
            console.print(f"[red]{t('cli.account.add.reserved', name=name)}[/red]")
            raise SystemExit(2)
        entries.append((profiles.DEFAULT_MAIN_NAME, profiles.DEFAULT_MAIN_CONFIG_DIR))
    entries.append((name, profiles.abbreviate_home(profile_dir)))

    # 先に設定ファイルの編集結果を作る。ここで失敗すれば、何も作らずに終われる。
    # Work out the edited config first: if that fails, nothing has been created.
    original = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    try:
        new_text = profiles.add_profiles_to_config_text(original, entries)
    except profiles.ConfigEditError as exc:
        console.print(f"[red]{t('cli.account.add.config_failed', path=config_path, error=exc)}[/red]")
        raise SystemExit(1) from exc

    profile_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    console.print(t("cli.account.add.dir_ready", path=profile_dir))

    if not args.no_share and profile_dir != main_dir:
        try:
            linked, left_alone = profiles.share_with_main(profile_dir, main_dir)
        except OSError as exc:
            # シンボリックリンクを作れない環境(権限の無いWindows等)。共有なしで続ける。
            # Symlinks unavailable (Windows without the privilege, ...): carry on unshared.
            console.print(f"[yellow]{t('cli.account.add.share_failed', error=exc)}[/yellow]")
        else:
            if linked:
                console.print(t("cli.account.add.shared", entries=", ".join(linked), path=main_dir))
            if left_alone:
                console.print(f"[dim]{t('cli.account.add.kept', entries=', '.join(left_alone))}[/dim]")

    backup = profiles.write_config_with_backup(config_path, new_text)
    console.print(
        t("cli.account.add.config_written", path=config_path, names=", ".join(n for n, _ in entries))
    )
    if backup is not None:
        console.print(f"[dim]{t('cli.models.picker.backup', path=backup)}[/dim]")

    login_command = f"{profiles.CONFIG_DIR_ENV_VAR}={profiles.abbreviate_home(profile_dir)} claude auth login"
    claude = shutil.which("claude")
    if args.no_login or claude is None:
        console.print(t("cli.account.add.login_later", command=login_command))
    else:
        # サインインはClaude Code自身に任せる。トークンはClaude Codeがプロファイルへ保存する。
        # Sign-in is left to Claude Code, which stores the token in the profile itself.
        console.print(t("cli.account.add.login_now", name=name))
        code = subprocess.call(
            [claude, "auth", "login"],
            env={**os.environ, profiles.CONFIG_DIR_ENV_VAR: str(profile_dir)},
        )
        if code != 0:
            console.print(f"[yellow]{t('cli.account.add.login_failed', command=login_command)}[/yellow]")
    console.print(t("cli.account.add.next"))


def _run_account_freeze(args: argparse.Namespace, frozen: bool) -> None:
    """``claude-spillway account freeze|unfreeze NAME``: set an account aside, or bring it back.

    Only the profile's ``frozen`` line in the config changes. A running proxy
    notices the edit by itself; the launcher reads the config at every start.

    ``claude-spillway account freeze|unfreeze NAME``: アカウントの凍結と解除。
    変わるのは設定ファイル中のそのプロファイルの ``frozen`` の行だけである。
    稼働中のプロキシは変更を自分で検知し、起動ラッパーは起動のたびに設定を読む。
    """
    from . import profiles

    name: str = args.name
    config_path = resolve_config_path(args.config)
    if config_path is None or not config_path.exists():
        console.print(f"[yellow]{t('cli.account.not_configured')}[/yellow]")
        raise SystemExit(1)
    settings = _read_settings(config_path)
    accounts = settings.accounts
    profile = next((p for p in accounts.profiles if p.name == name), None)
    if profile is None:
        known = ", ".join(p.name for p in accounts.profiles) or "-"
        console.print(f"[red]{t('cli.account.unknown', name=name, known=known)}[/red]")
        raise SystemExit(2)
    if profile.frozen == frozen:
        console.print(t("cli.account.already_frozen" if frozen else "cli.account.not_frozen", name=name))
        return
    if frozen and len(accounts.active_profiles()) == 1:
        # 最後の1つまで凍結すると、起動ラッパーは何も選べなくなる。
        # Freezing the last one would leave the launcher nothing to choose.
        console.print(f"[red]{t('cli.account.freeze_last', name=name)}[/red]")
        raise SystemExit(2)

    original = config_path.read_text(encoding="utf-8")
    try:
        new_text = profiles.set_frozen_in_config_text(original, name, frozen)
    except profiles.ConfigEditError as exc:
        console.print(f"[red]{t('cli.account.add.config_failed', path=config_path, error=exc)}[/red]")
        raise SystemExit(1) from exc
    backup = profiles.write_config_with_backup(config_path, new_text)
    console.print(t("cli.account.frozen" if frozen else "cli.account.unfrozen", name=name, path=config_path))
    if backup is not None:
        console.print(f"[dim]{t('cli.models.picker.backup', path=backup)}[/dim]")
    if frozen:
        # 凍結中のアカウントを指す固定は残すが、効かないことを知らせる。
        # Pins to the account are kept, but say that they no longer apply.
        pinned = [d for d, pin in profiles.load_pins().items() if pin["account"] == name]
        if pinned or profile.projects:
            listed = ", ".join([*profile.projects, *(profiles.abbreviate_home(Path(d)) for d in pinned)])
            console.print(f"[dim]{t('cli.account.frozen_pins', paths=listed)}[/dim]")
        console.print(f"[dim]{t('cli.account.frozen_note')}[/dim]")


def _run_account(args: argparse.Namespace) -> None:
    """``claude-spillway account``: show or pin the account a directory uses.

    ``claude-spillway account``: ディレクトリが使うアカウントの確認と固定。
    """
    import os

    from rich.table import Table

    from . import profiles

    if args.account_command in ("add", "append"):
        _run_account_add(args)
        return
    if args.account_command in ("freeze", "unfreeze"):
        _run_account_freeze(args, frozen=args.account_command == "freeze")
        return

    directory = (args.path or Path.cwd()).expanduser().resolve()

    if args.account_command == "unpin":
        removed = profiles.clear_pin(directory)
        console.print(t("cli.account.unpinned" if removed else "cli.account.no_pin", path=directory))
        return

    settings = _load_settings(args.config)
    accounts = settings.accounts
    if not accounts.profiles:
        console.print(f"[yellow]{t('cli.account.not_configured')}[/yellow]")
        raise SystemExit(1)

    if args.account_command == "pin":
        if args.name not in {profile.name for profile in accounts.profiles}:
            known = ", ".join(profile.name for profile in accounts.profiles)
            console.print(f"[red]{t('cli.account.unknown', name=args.name, known=known)}[/red]")
            raise SystemExit(2)
        profiles.set_pin(directory, args.name, once=args.once)
        key = "cli.account.pinned_once" if args.once else "cli.account.pinned"
        console.print(t(key, path=directory, name=args.name))
        console.print(f"[dim]{t('cli.account.pin_saved', path=profiles.pins_path())}[/dim]")
        if any(p.name == args.name and p.frozen for p in accounts.profiles):
            # 固定はできるが、凍結中は効かない / pinned, but it will not apply while frozen
            console.print(f"[yellow]{t('cli.account.pin_frozen', name=args.name)}[/yellow]")
        return

    # list: 各プロファイルの残量と、このディレクトリで選ばれるアカウントを表示する。
    # list: each profile's headroom, and the account this directory would get.
    status = profiles.fetch_status(settings)
    tracked = [item for item in (status or {}).get("accounts") or [] if isinstance(item, dict)]
    if status is None:
        console.print(f"[yellow]{t('cli.account.proxy_unreachable')}[/yellow]")
    pins = profiles.load_pins()
    try:
        choice = profiles.choose_account(
            accounts, directory, os.environ, status, pins, recent=profiles.load_recent()
        )
    except profiles.UnknownAccountError as exc:
        console.print(f"[red]{exc}[/red]")
        raise SystemExit(2) from exc

    table = Table(title=t("cli.account.list.title"))
    table.add_column(t("cli.account.col.name"))
    # 長いパスは省略せず折り返す / long paths wrap rather than get cut
    table.add_column(t("cli.account.col.config_dir"), overflow="fold")
    table.add_column(t("cli.account.col.organization"))
    # 窓ごとの残量と、選択に使う総合値(最も逼迫した窓の残量)。
    # Headroom per window, then the overall figure the choice is made on (the
    # tightest of them).
    table.add_column(t("cli.account.col.window_5h"), justify="right")
    table.add_column(t("cli.account.col.window_7d"), justify="right")
    table.add_column(t("cli.account.col.fable"), justify="right")
    table.add_column(t("cli.account.col.remaining"), justify="right")
    # 長いパスは省略せず折り返す / long paths wrap rather than get cut
    table.add_column(t("cli.account.col.projects"), overflow="fold")
    for profile in accounts.profiles:
        _, organization_id = profiles.profile_identity(profile)
        account = profiles.match_tracked_account(profile, tracked)
        reading = (account or {}).get("anthropic") or {}
        windows = profiles.window_remaining(reading)
        remaining = (
            profiles.effective_remaining(reading, include_fable=accounts.consider_fable)
            if account
            else None
        )
        chosen = choice.profile is not None and choice.profile.name == profile.name
        if chosen:
            label = f"[bold green]{profile.name} *[/bold green]"
        elif profile.frozen:
            # 凍結中: 選ばれず、プロキシも残量を確認しない(数値は出ない)。
            # Frozen: never chosen, and the proxy does not check it (no numbers).
            label = f"[dim]{profile.name} ({t('cli.account.frozen_mark')})[/dim]"
        else:
            label = profile.name
        table.add_row(
            label,
            profile.config_dir,
            # 組織IDは先頭だけを示す(照合できているかの確認用)。
            # Only the head of the organization ID: enough to see it was found.
            f"{organization_id[:8]}…" if organization_id else f"[red]{t('cli.account.unknown_org')}[/red]",
            _fmt_headroom(windows["5h"]),
            _fmt_headroom(windows["7d"]),
            # Fableだけの週次枠。選択に含めない設定のときは薄く表示する。
            # The Fable-only weekly allowance; dimmed when it is left out of the choice.
            _fmt_headroom(windows["fable"])
            if accounts.consider_fable
            else f"[dim]{_fmt_headroom(windows['fable'])}[/dim]",
            f"[bold]{_fmt_headroom(remaining)}[/bold]",
            # 設定の projects と、account pin による固定の両方を並べる。どちらも
            # 「このディレクトリはこのアカウント」という紐づけだからである。
            # Both the config's projects and the pins made with account pin:
            # each ties a directory to this account.
            "\n".join(
                [
                    *profile.projects,
                    *(
                        f"{profiles.abbreviate_home(Path(pinned_dir))} "
                        f"[dim]({t('cli.account.pin_once' if pin.get('once') else 'cli.account.pin_mark')})[/dim]"
                        for pinned_dir, pin in pins.items()
                        if pin["account"] == profile.name
                    ),
                ]
            )
            or "-",
        )
    console.print(table)
    # 設定に無いアカウントを指す固定は、起動時にエラーになる。黙って隠さず知らせる。
    # A pin naming an account the config no longer has fails at launch; say so.
    known_names = {profile.name for profile in accounts.profiles}
    for pinned_dir, pin in pins.items():
        if pin["account"] not in known_names:
            console.print(
                f"[yellow]{t('cli.account.pin_orphan', path=pinned_dir, name=pin['account'])}[/yellow]"
            )
    name = choice.profile.name if choice.profile is not None else "-"
    reason = choice.reason
    if (
        reason == "most_remaining"
        and choice.remaining is not None
        and choice.remaining.get(name) is None
    ):
        # プロキシがまだ見ていないアカウントは満タンとみなして選んでいる。
        # 「残量が最も多い」と言い切らず、その旨を示す。
        # Chosen because an account the proxy has not seen counts as full;
        # say that rather than claim it has the most left.
        reason = "unseen"
    console.print(
        t("cli.account.list.choice", path=directory, name=name, reason=t(f"cli.account.reason.{reason}"))
    )


def main() -> None:
    parser = _build_arg_parser()
    args = parser.parse_args()

    if args.command == "serve":
        _run_serve(args)
    elif args.command == "models":
        _run_models(args)
    elif args.command == "monitor":
        _run_monitor(args)
    elif args.command == "ollama-login":
        _run_ollama_login(args)
    elif args.command == "demo":
        _run_demo(args)
    elif args.command == "account":
        _run_account(args)


if __name__ == "__main__":
    main()
