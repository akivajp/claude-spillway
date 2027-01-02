"""Locale-aware message catalog for user-facing text.

The proxy is meant to be usable outside Japan as well, so every string that
is shown to a human defaults to English and is rendered in Japanese only
when the environment locale asks for it. Log records emitted through
``logging`` are intentionally left in English so that they stay greppable.

海外ユーザーの利用も想定しているため、ユーザーに見えるメッセージは
既定を英語とし、環境のロケールが日本語のときだけ日本語で表示する。
``logging`` 経由のログはgrepしやすさを優先して常に英語のままとする。
"""

from __future__ import annotations

import os
from collections.abc import Mapping

#: Explicit override that wins over every LC_*/LANG variable.
#: LC_*/LANG より優先される明示的な上書き用の環境変数。
LANGUAGE_ENV_OVERRIDE = "CLAUDE_SPILLWAY_LANG"

#: Locale environment variables, in the order they are consulted.
#: 参照するロケール環境変数(先に見つかったものを採用する)。
_LOCALE_ENV_NAMES = ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE")

#: Languages this catalog knows about. Anything else falls back to English.
#: このカタログが対応する言語。それ以外はすべて英語にフォールバックする。
_SUPPORTED_LANGUAGES = ("en", "ja")

_DEFAULT_LANGUAGE = "en"

#: Message catalog: key -> {language code -> text}.
#: Values are formatted with :meth:`str.format`, so ``{name}`` placeholders
#: are filled from the keyword arguments passed to :func:`t`.
#: Note: entries used as argparse ``help=`` must escape a literal percent
#: sign as ``%%`` because argparse applies %-formatting to help strings.
#:
#: メッセージカタログ: キー -> {言語コード -> 文言}。
#: 値は :meth:`str.format` で整形するため、``{name}`` は :func:`t` に渡した
#: キーワード引数で置換される。
#: 注意: argparse の ``help=`` に渡す項目は、argparse が%書式を適用する
#: 関係でリテラルの%を ``%%`` とエスケープしておく必要がある。
_MESSAGES: dict[str, dict[str, str]] = {
    # --- CLI ---------------------------------------------------------------
    "cli.description": {
        "en": (
            "Quota-aware failover proxy for Claude Code. "
            "When your Anthropic usage window (5h / weekly) runs low it automatically "
            "spills over to Ollama Cloud, and switches back once quota recovers."
        ),
        "ja": (
            "Claude Code用のquota連動フェイルオーバープロキシ。"
            "Anthropicの利用枠(5時間窓/週次窓)が逼迫すると自動的にOllama Cloudへ"
            "切り替え、回復したらAnthropicへ戻します。"
        ),
    },
    "cli.serve.help": {
        "en": "Start the proxy server",
        "ja": "プロキシサーバーを起動する",
    },
    "cli.serve.config": {
        "en": (
            "Path to the YAML config file "
            "(default: $CLAUDE_SPILLWAY_CONFIG, then the per-user config directory)"
        ),
        "ja": (
            "設定YAMLファイルへのパス"
            "(省略時: $CLAUDE_SPILLWAY_CONFIG → ユーザー設定ディレクトリ の順に探索)"
        ),
    },
    "cli.config.none": {
        "en": "(not found; using built-in defaults)",
        "ja": "(見つからないため組み込みのデフォルト値を使用)",
    },
    "cli.warn.config_missing": {
        "en": "warning: config file not found: {path} (continuing with built-in defaults)",
        "ja": "warning: 設定ファイルが見つかりません: {path} (組み込みのデフォルト値で続行します)",
    },
    "cli.serve.host": {
        "en": "Listen host (overrides the config file)",
        "ja": "待受ホスト(設定ファイルを上書き)",
    },
    "cli.serve.port": {
        "en": "Listen port (overrides the config file)",
        "ja": "待受ポート(設定ファイルを上書き)",
    },
    "cli.serve.fallback_threshold": {
        "en": "Fail over to Ollama once the remaining quota drops below this %% (default: 10)",
        "ja": "残量がこの%%を下回るとOllamaへフェイルオーバーする(デフォルト: 10)",
    },
    "cli.serve.recovery_threshold": {
        "en": "Switch back to Anthropic once the remaining quota recovers to this %% (default: 20)",
        "ja": "残量がこの%%まで回復するとAnthropicへ戻す(デフォルト: 20)",
    },
    "cli.serve.log_level": {
        "en": "Log level (DEBUG/INFO/WARNING/ERROR)",
        "ja": "ログレベル(DEBUG/INFO/WARNING/ERROR)",
    },
    "cli.monitor.help": {
        "en": "Watch a running proxy's status in a TUI",
        "ja": "稼働中プロキシの状態をTUIで監視する",
    },
    "cli.monitor.host": {
        "en": "Host of the proxy to watch",
        "ja": "監視対象プロキシのホスト",
    },
    "cli.monitor.port": {
        "en": "Port of the proxy to watch",
        "ja": "監視対象プロキシのポート",
    },
    "cli.monitor.interval": {
        "en": "Polling interval in seconds",
        "ja": "ポーリング間隔(秒)",
    },
    # --- demo ---------------------------------------------------------------
    "cli.demo.help": {
        "en": "Serve the dashboard over made-up data, to see what it looks like (relays nothing)",
        "ja": "作りもののデータでダッシュボードを配信し、見た目を確かめる(何も中継しない)",
    },
    "cli.demo.host": {"en": "Host to listen on", "ja": "待受ホスト"},
    "cli.demo.port": {"en": "Port to listen on", "ja": "待受ポート"},
    "cli.demo.started": {
        "en": (
            "Demo dashboard with made-up data: {url}\n"
            "TUI: claude-spillway monitor --port {port}\n"
            "This is not a proxy - do not point Claude Code at it. Ctrl+C to stop."
        ),
        "ja": (
            "作りもののデータによるデモ用ダッシュボード: {url}\n"
            "TUI: claude-spillway monitor --port {port}\n"
            "これはプロキシではありません(Claude Codeを向けないでください)。Ctrl+C で終了します。"
        ),
    },
    # --- account ------------------------------------------------------------
    "cli.account.help": {
        "en": "Show or pin which Claude account a directory's sessions use",
        "ja": "ディレクトリのセッションが使うClaudeアカウントを確認・固定する",
    },
    "cli.account.add.help": {
        "en": "Create a profile for another Claude account, add it to the config, and sign in",
        "ja": "別のClaudeアカウント用のプロファイルを作り、設定に追加して、サインインする",
    },
    "cli.account.add.name": {
        "en": "Name for the account (letters, digits, . _ -)",
        "ja": "アカウントに付ける名前(英数字と . _ -)",
    },
    "cli.account.add.config_dir": {
        "en": "The account's config directory (default: ~/.claude-profiles/NAME)",
        "ja": "アカウントの設定ディレクトリ(デフォルト: ~/.claude-profiles/名前)",
    },
    "cli.account.add.no_share": {
        "en": "Do not symlink history, plugins and settings from the main config directory",
        "ja": "メインの設定ディレクトリから履歴・プラグイン・設定をリンクしない",
    },
    "cli.account.add.no_login": {
        "en": "Do not start `claude auth login` afterwards",
        "ja": "続けて `claude auth login` を起動しない",
    },
    "cli.account.add.bad_name": {
        "en": "{name!r} cannot be used as an account name (letters, digits, . _ - only)",
        "ja": "{name!r} はアカウント名に使えません(英数字と . _ - のみ)",
    },
    "cli.account.add.exists": {
        "en": "An account named {name!r} is already configured.",
        "ja": "アカウント {name!r} は既に設定されています。",
    },
    "cli.account.add.reserved": {
        "en": "{name!r} is the name given to the account already in use; pick another.",
        "ja": "{name!r} は、いま使っているアカウントに付ける名前です。別の名前を指定してください。",
    },
    "cli.account.add.dir_in_use": {
        "en": "{path} is already the config directory of the account {name!r}.",
        "ja": "{path} は既にアカウント {name!r} の設定ディレクトリです。",
    },
    "cli.account.add.config_failed": {
        "en": "Could not edit {path}: {error}. Nothing was changed.",
        "ja": "{path} を編集できませんでした: {error}。何も変更していません。",
    },
    "cli.account.add.dir_ready": {
        "en": "Profile directory: {path}",
        "ja": "プロファイルのディレクトリ: {path}",
    },
    "cli.account.add.shared": {
        "en": "Shared with {path} by symlink: {entries}",
        "ja": "{path} とシンボリックリンクで共有: {entries}",
    },
    "cli.account.add.kept": {
        "en": "Already present in the profile, left as they are: {entries}",
        "ja": "プロファイルに既にあるため、そのままにしたもの: {entries}",
    },
    "cli.account.add.share_failed": {
        "en": "Could not create the symlinks ({error}); the profile is not shared.",
        "ja": "シンボリックリンクを作れませんでした({error})。共有なしで続けます。",
    },
    "cli.account.add.config_written": {
        "en": "Added to {path}: {names}",
        "ja": "{path} に追加: {names}",
    },
    "cli.account.add.login_now": {
        "en": "Signing in to the account {name!r} (Claude Code stores the sign-in in the profile):",
        "ja": "アカウント {name!r} にサインインします(サインイン情報はClaude Codeがプロファイルへ保存します):",
    },
    "cli.account.add.login_later": {
        "en": "Sign in to it with: {command}",
        "ja": "サインインは次のコマンドで行ってください: {command}",
    },
    "cli.account.add.login_failed": {
        "en": "The sign-in did not complete. Run it again with: {command}",
        "ja": "サインインが完了しませんでした。次のコマンドでやり直せます: {command}",
    },
    "cli.account.add.next": {
        "en": (
            "Restart the proxy to show the account's name on the dashboard. "
            "`claude-spillway account list` shows the accounts and which one this directory gets."
        ),
        "ja": (
            "ダッシュボードにアカウント名を出すには、プロキシを再起動してください。"
            "`claude-spillway account list` で、アカウントの一覧と、このディレクトリで選ばれるアカウントを確認できます。"
        ),
    },
    "cli.account.list.help": {
        "en": "List the configured accounts, their quota, and the one this directory would use",
        "ja": "設定されたアカウントと残量、このディレクトリで選ばれるアカウントを表示する",
    },
    "cli.account.pin.help": {
        "en": "Always use the named account for sessions started in a directory (and below it)",
        "ja": "ディレクトリ(とその配下)で始めるセッションに、常に指定のアカウントを使う",
    },
    "cli.account.pin.name": {
        "en": "Account name, as in the config's accounts.profiles",
        "ja": "アカウント名(設定の accounts.profiles の name)",
    },
    "cli.account.pin.once": {
        "en": "Apply to the next session only, then forget the pin",
        "ja": "次に始める1セッションだけに適用し、その後は固定を外す",
    },
    "cli.account.unpin.help": {
        "en": "Remove the pin on a directory",
        "ja": "ディレクトリへの固定を外す",
    },
    "cli.account.freeze.help": {
        "en": "Freeze an account: never choose it and stop watching its quota, keeping its profile and sign-in",
        "ja": "アカウントを凍結する(選ばず、quotaの監視もやめる。プロファイルとサインインは残す)",
    },
    "cli.account.unfreeze.help": {
        "en": "Unfreeze an account frozen with `account freeze`",
        "ja": "`account freeze` で凍結したアカウントを元に戻す",
    },
    "cli.account.frozen": {
        "en": "Froze account {name} (in {path}).",
        "ja": "アカウント {name} を凍結しました({path})。",
    },
    "cli.account.unfrozen": {
        "en": "Unfroze account {name} (in {path}).",
        "ja": "アカウント {name} の凍結を解除しました({path})。",
    },
    "cli.account.already_frozen": {
        "en": "Account {name} is already frozen.",
        "ja": "アカウント {name} は既に凍結されています。",
    },
    "cli.account.not_frozen": {
        "en": "Account {name} is not frozen.",
        "ja": "アカウント {name} は凍結されていません。",
    },
    "cli.account.freeze_last": {
        "en": "{name} is the only account not frozen; at least one has to stay usable.",
        "ja": "{name} は凍結されていない最後のアカウントです。少なくとも1つは使える状態にしてください。",
    },
    "cli.account.frozen_pins": {
        "en": "These projects / pins are kept, but passed over while it is frozen: {paths}",
        "ja": "次のプロジェクト・固定は残しますが、凍結中は無視します: {paths}",
    },
    "cli.account.frozen_note": {
        "en": "A running proxy picks this up by itself; sessions already open are not affected.",
        "ja": "稼働中のプロキシは自動で反映します。既に開いているセッションには影響しません。",
    },
    "cli.account.pin_frozen": {
        "en": "Account {name} is frozen: the pin takes effect once it is unfrozen.",
        "ja": "アカウント {name} は凍結中です。固定は凍結を解除してから効きます。",
    },
    "cli.account.frozen_mark": {"en": "frozen", "ja": "凍結中"},
    "cli.account.reason.all_frozen": {
        "en": "every account is frozen",
        "ja": "すべてのアカウントが凍結中",
    },
    "cli.account.path": {
        "en": "Directory to act on (default: the current directory)",
        "ja": "対象のディレクトリ(デフォルト: 現在のディレクトリ)",
    },
    "cli.account.not_configured": {
        "en": "No accounts are configured. Add an `accounts.profiles` section to the config.",
        "ja": "アカウントが設定されていません。設定に `accounts.profiles` を追加してください。",
    },
    "cli.account.unknown": {
        "en": "Unknown account {name!r} (configured: {known})",
        "ja": "アカウント {name!r} は設定にありません(設定済み: {known})",
    },
    "cli.account.pinned": {
        "en": "Sessions started in {path} now use the account {name!r}.",
        "ja": "{path} で始めるセッションは、アカウント {name!r} を使います。",
    },
    "cli.account.pinned_once": {
        "en": "The next session started in {path} uses the account {name!r}.",
        "ja": "{path} で次に始めるセッションだけ、アカウント {name!r} を使います。",
    },
    "cli.account.pin_saved": {
        "en": "Pins are kept in {path}, not in the config file; `claude-spillway account list` shows them.",
        "ja": "固定は設定ファイルではなく {path} に保存されます。`claude-spillway account list` で確認できます。",
    },
    # claude-spillway-launch --help
    "launch.usage": {
        "en": """\
usage: claude-spillway-launch COMMAND [ARGS...]

Start Claude Code under the Claude account chosen from the `accounts` section
of the claude-spillway config, by setting CLAUDE_CONFIG_DIR and then running
COMMAND with ARGS unchanged.

  Terminal : alias claude='claude-spillway-launch claude'
  VS Code  : set "claudeCode.claudeProcessWrapper" to this command's full path

The account is chosen in this order:
  1. the CLAUDE_SPILLWAY_ACCOUNT environment variable (this session only)
  2. a pin made with `claude-spillway account pin`
  3. a `projects` entry in the config
  4. the account with the most quota left
Accounts frozen with `claude-spillway account freeze` are never chosen.
An existing CLAUDE_CONFIG_DIR is respected. Without an `accounts` section
nothing is changed. When the chosen profile is signed in, CLAUDE_CODE_OAUTH_TOKEN,
ANTHROPIC_AUTH_TOKEN and ANTHROPIC_API_KEY are left out of the launch: they
would otherwise override the profile's sign-in.
See `claude-spillway account list` for the current choice.

options:
  -h, --help  show this help message and exit
""",
        "ja": """\
usage: claude-spillway-launch COMMAND [ARGS...]

claude-spillway の設定の `accounts` から選んだ Claude アカウントで、Claude Code を
起動します。CLAUDE_CONFIG_DIR を設定してから、COMMAND と ARGS をそのまま実行します。

  ターミナル: alias claude='claude-spillway-launch claude'
  VS Code   : 設定の "claudeCode.claudeProcessWrapper" に、このコマンドのフルパスを書く

アカウントは、次の順に選びます:
  1. 環境変数 CLAUDE_SPILLWAY_ACCOUNT（このセッションだけ）
  2. `claude-spillway account pin` による固定
  3. 設定の `projects` の指定
  4. 残量が最も多いアカウント
`claude-spillway account freeze` で凍結したアカウントは選びません。
CLAUDE_CONFIG_DIR が既に設定されていれば、そのまま使います。設定に `accounts` が
無ければ、何も変えません。選んだプロファイルがサインイン済みなら、
CLAUDE_CODE_OAUTH_TOKEN・ANTHROPIC_AUTH_TOKEN・ANTHROPIC_API_KEY は外して起動します
（残すと、プロファイルのサインインより優先されるため）。
今どのアカウントが選ばれるかは、`claude-spillway account list` で確認できます。

options:
  -h, --help  この説明を表示して終わる
""",
    },
    "cli.account.pin_mark": {"en": "pinned", "ja": "固定"},
    "cli.account.pin_once": {"en": "pinned, next session only", "ja": "固定・次の1回のみ"},
    "cli.account.pin_orphan": {
        "en": "{path} is pinned to {name!r}, which is not in the config. Remove it with `claude-spillway account unpin --path {path}`.",
        "ja": "{path} はアカウント {name!r} に固定されていますが、設定にありません。`claude-spillway account unpin --path {path}` で外してください。",
    },
    "cli.account.unpinned": {
        "en": "Removed the pin on {path}.",
        "ja": "{path} への固定を外しました。",
    },
    "cli.account.no_pin": {
        "en": "There is no pin on {path}.",
        "ja": "{path} には固定がありません。",
    },
    "cli.account.proxy_unreachable": {
        "en": "The proxy could not be reached, so quota is unknown.",
        "ja": "プロキシに接続できないため、残量は分かりません。",
    },
    "cli.account.unknown_org": {"en": "not found", "ja": "不明"},
    "cli.account.list.title": {"en": "Claude accounts", "ja": "Claudeアカウント"},
    "cli.account.col.name": {"en": "name", "ja": "名前"},
    "cli.account.col.config_dir": {"en": "config dir", "ja": "設定ディレクトリ"},
    "cli.account.col.organization": {"en": "organization", "ja": "組織"},
    "cli.account.col.remaining": {"en": "overall", "ja": "総合"},
    "cli.account.col.window_5h": {"en": "5h", "ja": "5時間"},
    "cli.account.col.window_7d": {"en": "weekly", "ja": "週次"},
    "cli.account.col.fable": {"en": "Fable", "ja": "Fable"},
    "cli.account.col.projects": {"en": "projects / pins", "ja": "プロジェクト・固定"},
    "cli.account.list.choice": {
        "en": "A session started in {path} would use: {name} ({reason})",
        "ja": "{path} で始めるセッションが使うアカウント: {name} ({reason})",
    },
    "cli.account.reason.not_configured": {"en": "no accounts configured", "ja": "アカウント未設定"},
    "cli.account.reason.env": {
        "en": "CLAUDE_SPILLWAY_ACCOUNT is set",
        "ja": "CLAUDE_SPILLWAY_ACCOUNT の指定",
    },
    "cli.account.reason.config_dir_set": {
        "en": "CLAUDE_CONFIG_DIR is already set and is left as is",
        "ja": "CLAUDE_CONFIG_DIR が設定済みのため、そのまま使う",
    },
    "cli.account.reason.pin": {"en": "pinned", "ja": "固定"},
    "cli.account.reason.project": {
        "en": "a projects entry in the config",
        "ja": "設定の projects に一致",
    },
    "cli.account.reason.first": {"en": "the first profile", "ja": "先頭のプロファイル"},
    "cli.account.reason.proxy_unreachable": {
        "en": "the first profile; quota is unknown",
        "ja": "先頭のプロファイル(残量が不明のため)",
    },
    "cli.account.reason.unseen": {
        "en": "not seen by the proxy yet, so counted as full",
        "ja": "プロキシがまだ観測していないため、満タンとみなす",
    },
    "cli.account.reason.sticky": {
        "en": "kept from the recent choice for this directory",
        "ja": "このディレクトリでの直近の選択を継続",
    },
    "cli.account.reason.most_remaining": {
        "en": "its tightest window has the most left",
        "ja": "残量に最も余裕がある",
    },
    # --- ollama-login -------------------------------------------------------
    # argparse のヘルプ文言は % を %% とエスケープする必要がある(ここでは未使用)。
    # argparse help strings would need %% for a literal percent (none used here).
    "cli.login.help": {
        "en": "Sign in to ollama.com in a browser and save the session cookie (to read Ollama's quota)",
        "ja": "ブラウザでollama.comにログインし、セッションCookieを保存する(Ollamaのquota取得用)",
    },
    "cli.login.config": {
        "en": "Config file path (defaults to the OS-standard location)",
        "ja": "設定ファイルのパス(省略時はOS標準の場所)",
    },
    "cli.login.headed": {
        "en": "Always open the browser window, even if the saved profile is still signed in",
        "ja": "保存済みプロファイルがログイン済みでも、常にブラウザを画面に出す",
    },
    "cli.login.timeout": {
        "en": "Seconds to wait for the sign-in to finish (default: 600)",
        "ja": "ログイン完了を待つ秒数(デフォルト: 600)",
    },
    "cli.login.channel": {
        "en": "Browser to drive: chrome / msedge (installed) or chromium (`playwright install chromium`)",
        "ja": "使うブラウザ: chrome / msedge (インストール済みのもの) または chromium (`playwright install chromium` が必要)",
    },
    "cli.login.profile_dir": {
        "en": "Browser profile directory (default: <user data dir>/ollama-profile)",
        "ja": "ブラウザプロファイルのディレクトリ(デフォルト: <ユーザーデータディレクトリ>/ollama-profile)",
    },
    "cli.login.session_file": {
        "en": "Where to save the session (default: ollama.session_file in the config)",
        "ja": "セッションの保存先(デフォルト: 設定の ollama.session_file)",
    },
    "cli.login.no_playwright": {
        "en": (
            "Playwright is not installed. Install the login extra, e.g. "
            "`uv tool install 'claude-spillway[login]'` (or `pip install 'claude-spillway[login]'`)."
        ),
        "ja": (
            "Playwrightがインストールされていません。login extra を入れてください。例: "
            "`uv tool install 'claude-spillway[login]'` (または `pip install 'claude-spillway[login]'`)"
        ),
    },
    "cli.login.checking": {
        "en": "Checking whether the saved profile is still signed in ({profile}) ...",
        "ja": "保存済みプロファイルがログイン済みか確認しています ({profile}) ...",
    },
    "cli.login.opening": {
        "en": "Opening a browser window: sign in to ollama.com there (waiting up to {timeout}s).",
        "ja": "ブラウザを開きます。そこでollama.comにログインしてください(最大{timeout}秒待ちます)。",
    },
    "cli.login.browser_error": {
        "en": "Could not start the browser: {error}",
        "ja": "ブラウザを起動できませんでした: {error}",
    },
    "cli.login.browser_hint": {
        "en": (
            "Signing in needs a screen. Over SSH, point DISPLAY (and XAUTHORITY) at the desktop "
            "session, or run this on a machine with a screen. Without Chrome, try --channel chromium "
            "after `playwright install chromium`."
        ),
        "ja": (
            "ログインには画面が必要です。SSH経由の場合は DISPLAY (と XAUTHORITY) をデスクトップの"
            "セッションに向けるか、画面のあるマシンで実行してください。Chromeが無い場合は "
            "`playwright install chromium` の後に --channel chromium を試してください。"
        ),
    },
    "cli.login.failed": {
        "en": "No signed-in session was obtained (timed out, or the window was closed).",
        "ja": "ログイン済みのセッションを取得できませんでした(タイムアウト、またはウィンドウが閉じられました)。",
    },
    "cli.login.saved": {"en": "Saved the session to {path}", "ja": "セッションを保存しました: {path}"},
    "cli.login.expires": {
        "en": "Session expires: {date} (in {days} days)",
        "ja": "セッションの有効期限: {date} (あと{days}日)",
    },
    "cli.login.quota": {
        "en": "Ollama quota used: session {session} / weekly {weekly}",
        "ja": "Ollamaのquota使用率: セッション窓 {session} / 週次窓 {weekly}",
    },
    "cli.login.overridden": {
        "en": "Note: ollama.session_cookie is set in the config and takes precedence over this file.",
        "ja": "注意: 設定で ollama.session_cookie が指定されているため、このファイルより優先されます。",
    },
    "cli.login.picked_up": {
        "en": "A running proxy picks it up on its next reading; no restart needed.",
        "ja": "稼働中のプロキシは次回の取得時に自動で読み込みます(再起動は不要です)。",
    },
    "cli.models.help": {
        "en": "List the Ollama Cloud models, and optionally add them to Claude Code's /model picker",
        "ja": "Ollama Cloudのモデル一覧を表示し、必要ならClaude Codeの /model 一覧へ登録する",
    },
    "cli.models.config": {
        "en": "Path to the YAML config file (same lookup as 'serve')",
        "ja": "設定YAMLファイルへのパス('serve' と同じ探索順)",
    },
    "cli.models.sync_picker": {
        "en": (
            "Write the models into the modelPicker key of Claude Code's settings file "
            "so they appear in /model"
        ),
        "ja": (
            "Claude Code設定ファイルの modelPicker キーへモデルを書き出し、"
            "/model の一覧に出るようにする"
        ),
    },
    "cli.models.settings": {
        "en": "Claude Code settings file to update (overrides the config file)",
        "ja": "書き換える対象のClaude Code設定ファイル(設定ファイルを上書き)",
    },
    "cli.models.pick": {
        "en": "Choose interactively which models get a /model row (use together with --sync-picker)",
        "ja": "どのモデルを /model へ登録するか対話的に選ぶ(--sync-picker と併用)",
    },
    "cli.models.include": {
        "en": (
            "fnmatch pattern of models to register; may be repeated or comma-separated "
            "(overrides the config file)"
        ),
        "ja": (
            "登録対象とするモデルの fnmatch パターン。繰り返しまたはカンマ区切りで"
            "指定可(設定ファイルを上書き)"
        ),
    },
    "cli.models.exclude": {
        "en": "fnmatch pattern of models to exclude; repeat or comma-separate like --include",
        "ja": "登録対象から外すモデルの fnmatch パターン。--include と同様に指定可",
    },
    "cli.models.pick.title": {
        "en": "Models to register with /model",
        "ja": "/model に登録するモデル",
    },
    "cli.models.pick.howto": {
        "en": (
            "Enter row numbers to toggle (space-separated): a = all, n = none, "
            "Enter = confirm, q = cancel"
        ),
        "ja": (
            "切り替える行番号をスペース区切りで入力: a = 全選択, n = 全解除, "
            "Enter = 確定, q = 中止"
        ),
    },
    "cli.models.pick.invalid": {
        "en": "input not understood: {text} (selections made so far are kept)",
        "ja": "解釈できない入力です: {text} (ここまでの選択は保持されます)",
    },
    "cli.models.pick.cancelled": {
        "en": "cancelled; nothing was written.",
        "ja": "中止しました。書き込みは行われていません。",
    },
    "cli.models.pick.empty": {
        "en": "nothing selected; the settings file was left untouched.",
        "ja": "何も選択されていません。設定ファイルは変更していません。",
    },
    "cli.models.pick.no_tty": {
        "en": "--pick needs an interactive terminal. Use --include/--exclude instead.",
        "ja": "--pick には対話端末が必要です。代わりに --include/--exclude を使ってください。",
    },
    "cli.models.dry_run": {
        "en": "Show what would be written without touching the settings file",
        "ja": "設定ファイルを書き換えず、書き込まれる内容だけを表示する",
    },
    "cli.models.table.title": {
        "en": "Ollama Cloud models",
        "ja": "Ollama Cloud のモデル一覧",
    },
    "cli.models.col.model": {
        "en": "Model name to select",
        "ja": "指定するモデル名",
    },
    "cli.models.col.discovered": {
        "en": "As Ollama lists it",
        "ja": "Ollama上の表記",
    },
    "cli.models.col.picker": {
        "en": "/model",
        "ja": "/model",
    },
    "cli.models.col.behaves_as": {
        "en": "behavesAs",
        "ja": "behavesAs",
    },
    "cli.models.picker.included": {
        "en": "yes",
        "ja": "対象",
    },
    "cli.models.picker.excluded": {
        "en": "-",
        "ja": "-",
    },
    "cli.models.error.no_key": {
        "en": "error: ollama.api_key is not set, so the model list cannot be read.",
        "ja": "error: ollama.api_key が未設定のため、モデル一覧を取得できません。",
    },
    "cli.models.error.request": {
        "en": "error: could not reach Ollama Cloud: {error}",
        "ja": "error: Ollama Cloud へ接続できませんでした: {error}",
    },
    "cli.models.error.status": {
        "en": "error: Ollama Cloud returned HTTP {status} for the model listing.",
        "ja": "error: Ollama Cloud のモデル一覧取得が HTTP {status} を返しました。",
    },
    "cli.models.error.empty": {
        "en": "error: Ollama Cloud reported no models.",
        "ja": "error: Ollama Cloud からモデルが1件も返りませんでした。",
    },
    "cli.models.direct.on": {
        "en": (
            "direct routing is on: selecting one of these in Claude Code sends the request "
            "straight to Ollama Cloud, whatever your Anthropic quota looks like."
        ),
        "ja": (
            "直結が有効です: Claude Codeでこれらのモデルを選ぶと、Anthropicのquotaの"
            "状態に関わらずリクエストがOllama Cloudへ直接送られます。"
        ),
    },
    "cli.models.direct.off": {
        "en": (
            "direct routing is off (direct_models.enabled: false), so these names are still "
            "relayed to Anthropic and will be rejected as unknown models."
        ),
        "ja": (
            "直結が無効です(direct_models.enabled: false)。これらの名前は引き続き"
            "Anthropicへ中継され、未知のモデルとして拒否されます。"
        ),
    },
    "cli.models.error.settings": {
        "en": "error: could not update {path}: {error}",
        "ja": "error: {path} を更新できませんでした: {error}",
    },
    "cli.models.picker.written": {
        "en": "wrote {count} row(s) to {setting} in {path}",
        "ja": "{path} の {setting} に {count} 件の行を書き込みました",
    },
    "cli.models.picker.backup": {
        "en": "previous contents kept at {path}",
        "ja": "書き換え前の内容を {path} に退避しました",
    },
    "cli.models.picker.dry_run": {
        "en": "dry run: {path} was not modified. It would receive:",
        "ja": "dry run: {path} は変更していません。書き込まれる内容は次のとおりです:",
    },
    "cli.models.picker.empty": {
        "en": (
            "warning: no model matched the picker filters, so /model would lose every "
            "Ollama row. Check direct_models.picker.include / exclude."
        ),
        "ja": (
            "warning: ピッカーのフィルタに一致するモデルがありません。このまま書き込むと"
            "/model からOllamaの行がすべて消えます。"
            "direct_models.picker.include / exclude を確認してください。"
        ),
    },
    "cli.models.picker.next": {
        "en": (
            "restart Claude Code, then pick one from /model. Claude Code saves the choice "
            "into the 'model' key of the same file, so it is restored next time."
        ),
        "ja": (
            "Claude Codeを再起動し、/model から選択してください。選択内容はClaude Codeが"
            "同じファイルの 'model' キーへ保存するため、次回起動時にも引き継がれます。"
        ),
    },
    "cli.models.picker.hint": {
        "en": "run with --sync-picker to add these to Claude Code's /model list",
        "ja": "--sync-picker を付けて実行すると、Claude Codeの /model 一覧へ登録できます",
    },
    "cli.warn.no_ollama_key": {
        "en": "warning: ollama.api_key is not set, so the proxy will not fail over to Ollama Cloud.",
        "ja": "warning: ollama.api_key が未設定です。残量が少なくなってもOllama Cloudには切り替わりません。",
    },
    "cli.warn.no_loopback": {
        "en": (
            "warning: listen.allowed_networks does not include loopback, so Claude Code and "
            "claude-spillway commands on this machine are refused at {address}. "
            'Add "loopback" unless that is what you want.'
        ),
        "ja": (
            "warning: listen.allowed_networks に loopback が含まれていません。この機械のClaude Codeや"
            "claude-spillwayのコマンドが {address} に接続しても断られます。"
            '意図したものでなければ "loopback" を追加してください。'
        ),
    },
    "cli.error.config_invalid": {
        "en": "error: the config has a mistake ({path})",
        "ja": "error: 設定に誤りがあります ({path})",
    },
    # --- monitor TUI -------------------------------------------------------
    "monitor.error.title": {
        "en": "Connection error",
        "ja": "接続エラー",
    },
    "monitor.error.body": {
        "en": "cannot connect to {url}: {error}",
        "ja": "{url} に接続できません: {error}",
    },
    "monitor.error.refused": {
        "en": "{url} refused the request: {message}",
        "ja": "{url} に断られました: {message}",
    },
    "monitor.waiting.title": {
        "en": "Waiting",
        "ja": "待機中",
    },
    "monitor.waiting.body": {
        "en": (
            "No request has gone through this proxy yet.\n"
            "Point ANTHROPIC_BASE_URL at this proxy and send any request\n"
            "from Claude Code, and the quota status will show up here."
        ),
        "ja": (
            "まだこのプロキシを経由したリクエストが観測されていません。\n"
            "ANTHROPIC_BASE_URL をこのプロキシに向けて Claude Code から\n"
            "何かリクエストを送ると、ここにquota状況が表示されます。"
        ),
    },
    "monitor.quota.title": {
        "en": "Anthropic quota",
        "ja": "Anthropic quota",
    },
    "monitor.col.metric": {"en": "metric", "ja": "指標"},
    "monitor.col.remaining": {"en": "remaining", "ja": "残量"},
    "monitor.col.observed_at": {"en": "observed at", "ja": "観測時刻"},
    "monitor.row.window_5h": {"en": "5h window", "ja": "5時間窓"},
    "monitor.row.window_7d": {"en": "weekly window", "ja": "週次窓"},
    "monitor.row.window_7d_fable": {"en": "Fable weekly limit", "ja": "Fable週次枠"},
    "monitor.row.fable_observed": {
        "en": "Fable limit observed at",
        "ja": "Fable週次枠の観測時刻",
    },
    "monitor.row.requests": {
        "en": "requests (API-key billing)",
        "ja": "リクエスト数(APIキー課金時)",
    },
    "monitor.row.tokens": {
        "en": "tokens (API-key billing)",
        "ja": "トークン数(APIキー課金時)",
    },
    "monitor.col.resets_at": {"en": "resets", "ja": "リセット"},
    "monitor.reset.in": {"en": "in {delta}", "ja": "{delta}後"},
    "monitor.reset.days": {"en": "{d}d{h}h", "ja": "{d}日{h}時間"},
    "monitor.reset.hours": {"en": "{h}h{m}m", "ja": "{h}時間{m}分"},
    "monitor.reset.minutes": {"en": "{m}m", "ja": "{m}分"},
    "monitor.source.headers": {
        "en": "relayed response headers",
        "ja": "中継レスポンスのヘッダー",
    },
    "monitor.source.usage_api": {
        "en": "usage endpoint (no quota consumed)",
        "ja": "使用量エンドポイント (quota消費なし)",
    },
    "monitor.row.min_remaining": {
        "en": "min. remaining (used for switching)",
        "ja": "判定に使う最小残量",
    },
    "monitor.row.session_window": {"en": "session window", "ja": "セッション窓"},
    "monitor.row.weekly_window": {"en": "weekly window", "ja": "週次窓"},
    "monitor.row.consecutive_failures": {"en": "consecutive failures", "ja": "連続失敗数"},
    "monitor.row.top_models": {"en": "most used (weekly)", "ja": "利用の多いモデル(週次)"},
    "monitor.row.usage_problem": {"en": "quota reading", "ja": "quota取得"},
    # Why Ollama's quota cannot be read; keyed by recovery.OLLAMA_PROBLEM_CODES.
    # Ollamaのquotaを読めない理由。recovery.OLLAMA_PROBLEM_CODES と対応する。
    "monitor.ollama.problem.session_expired": {
        "en": "ollama.com session expired: run `claude-spillway ollama-login`",
        "ja": "ollama.comのセッションが失効しました。claude-spillway ollama-login を実行してください",
    },
    "monitor.ollama.problem.page_not_understood": {
        "en": "the ollama.com usage page could not be read (its layout may have changed)",
        "ja": "ollama.comの使用量ページを解釈できません(ページ構成が変わった可能性があります)",
    },
    "monitor.ollama.problem.api_no_utilization": {
        "en": "Ollama's API no longer reports quota: run `claude-spillway ollama-login`",
        "ja": "OllamaのAPIはquotaを返さなくなりました。claude-spillway ollama-login を実行してください",
    },
    "monitor.row.session_expires": {"en": "ollama.com session", "ja": "ollama.comセッション"},
    "monitor.session.days_left": {"en": "{date} (in {days} days)", "ja": "{date} (あと{days}日)"},
    "monitor.session.expired": {"en": "{date} (expired)", "ja": "{date} (失効)"},
    "monitor.ollama.no_reset": {
        "en": "Ollama reports no reset times",
        "ja": "Ollamaはリセット時刻を返しません",
    },
    "monitor.footer.policy": {
        "en": "policy: {policy} ({reason})",
        "ja": "ポリシー: {policy} ({reason})",
    },
    "monitor.ollama.title": {
        "en": "Ollama Cloud",
        "ja": "Ollama Cloud",
    },
    "monitor.col.item": {"en": "item", "ja": "項目"},
    "monitor.col.value": {"en": "value", "ja": "値"},
    "monitor.row.relayed": {"en": "requests relayed", "ja": "中継リクエスト数"},
    "monitor.row.failed": {"en": "failures", "ja": "失敗数"},
    "monitor.row.last_status": {"en": "last status code", "ja": "直近ステータスコード"},
    "monitor.row.last_request_at": {"en": "last request at", "ja": "直近リクエスト時刻"},
    "monitor.row.last_error": {"en": "last error", "ja": "直近エラー"},
    # Rendered by rich, not argparse, so a literal percent stays single here.
    # ここは argparse ではなく rich で描画するため、%はエスケープ不要。
    "monitor.footer.thresholds": {
        "en": (
            "fallback: switch over below {fallback}% remaining / "
            "recovery: switch back at {recovery}% remaining or above"
        ),
        "ja": ("fallback閾値: 残り{fallback}% 未満で切替 / recovery閾値: 残り{recovery}%以上で復帰"),
    },
    # Shown in place of the thresholds and policy while Ollama cannot be used at
    # all; the reasons are keyed by quota.OLLAMA_UNAVAILABLE_REASONS.
    # Ollamaがそもそも使えない間、閾値とポリシーの代わりに表示する。理由は
    # quota.OLLAMA_UNAVAILABLE_REASONS と対応する。
    "monitor.footer.fallback_off": {
        "en": "failover off: {reason}",
        "ja": "フォールバック停止中: {reason}",
    },
    "monitor.ollama.unavailable.not_configured": {
        "en": "Ollama Cloud is not configured",
        "ja": "Ollama Cloudが未設定です",
    },
    "monitor.ollama.unavailable.no_allocation": {
        "en": "the Ollama Cloud account has no usage allowance",
        "ja": "Ollama Cloudのアカウントに利用枠がありません",
    },
    "monitor.ollama.unavailable.payment_required": {
        "en": "Ollama Cloud answered 402 (payment required)",
        "ja": "Ollama Cloudが402(支払いが必要)を返しました",
    },
    # --- Browser dashboard / ブラウザ用ダッシュボード -----------------------
    # Only strings the TUI has no equivalent for live here; everything the two
    # views share is reused from the monitor.* keys above, so the two never
    # drift apart in wording.
    # TUIに対応する語のないものだけをここに置く。両方の画面で共通する語は
    # 上の monitor.* を再利用し、文言が二重管理で食い違わないようにする。
    # 言語名は各言語自身の呼び名(自称)で書く。切替UIの選択肢は、その言語を
    # 読む人に読めなければ意味がないため、翻訳ではなく自称を使う。
    # Each language names itself: an option in a language switcher is useless
    # unless it is legible to the person looking for that language.
    "dashboard.language.name": {"en": "English", "ja": "日本語"},
    "dashboard.badge.anthropic": {"en": "ANTHROPIC", "ja": "ANTHROPIC"},
    "dashboard.badge.fallback": {"en": "OLLAMA (fallback)", "ja": "OLLAMA (フォールバック中)"},
    "dashboard.badge.offline": {"en": "UNREACHABLE", "ja": "接続不能"},
    "dashboard.refresh": {"en": "refresh", "ja": "更新間隔"},
    "dashboard.paused": {"en": "paused", "ja": "停止"},
    "dashboard.unreachable": {
        "en": "Cannot reach the proxy ({error}). Claude Code cannot reach it either while this lasts.",
        "ja": "プロキシに接続できません ({error})。この状態ではClaude Codeからも接続できません。",
    },
    "dashboard.failed_suffix": {"en": "failed", "ja": "失敗"},
    "dashboard.policy": {"en": "policy: {policy}", "ja": "ポリシー: {policy}"},
    "dashboard.uptime": {"en": "uptime: {h}h{m}m", "ja": "稼働時間: {h}時間{m}分"},
    "dashboard.mark.fallback": {
        "en": "fallback threshold: switches to Ollama below this",
        "ja": "fallback閾値: ここを下回るとOllamaへ切り替わる",
    },
    "dashboard.mark.recovery": {
        "en": "recovery threshold: switches back to Anthropic at or above this",
        "ja": "recovery閾値: ここまで回復するとAnthropicへ戻る",
    },
    "dashboard.ollama.sub": {
        "en": "account-wide usage, read from ollama.com",
        "ja": "ollama.comから読んだアカウント全体の使用状況",
    },
    "dashboard.ollama.estimate_note": {
        "en": (
            "Ollama reports no reset times. The ~ values are upper bounds inferred "
            "from when utilization was seen to rise, so the real reset may be earlier."
        ),
        "ja": (
            "Ollamaはリセット時刻を返しません。~ 付きの値は利用率の上昇から推定した"
            "上限であり、実際のリセットはこれより早い可能性があります。"
        ),
    },
}

#: Cached result of :func:`detect_language`. ``None`` means "not resolved yet".
#: :func:`detect_language` の結果キャッシュ。``None`` は未解決を意味する。
_language: str | None = None


def _normalize(raw: str) -> str | None:
    """Map a raw locale string to a supported language code, or ``None``.

    ``ja``, ``ja_JP``, ``ja_JP.UTF-8`` and ``ja:en`` all resolve to Japanese.
    ``C`` / ``POSIX`` explicitly mean "no localization", i.e. English.

    ``ja`` / ``ja_JP`` / ``ja_JP.UTF-8`` / ``ja:en`` はいずれも日本語と判定する。
    ``C`` / ``POSIX`` は「ローカライズしない」の意なので英語と判定する。
    """
    value = raw.strip().lower()
    if not value:
        return None
    if value in ("c", "posix"):
        return _DEFAULT_LANGUAGE
    # LANGUAGE may hold a colon-separated priority list such as "ja:en".
    # LANGUAGE は "ja:en" のようなコロン区切りの優先順リストになりうる。
    for candidate in value.split(":"):
        code = candidate.split(".")[0].split("_")[0].split("-")[0]
        if code in _SUPPORTED_LANGUAGES:
            return code
    return None


def supported_languages() -> tuple[str, ...]:
    """Return the language codes this catalog can render.

    このカタログが表示できる言語コードを返す。
    """
    return _SUPPORTED_LANGUAGES


def negotiate_language(accept_language: str | None) -> str | None:
    """Pick a supported language from an HTTP ``Accept-Language`` header.

    Returns ``None`` when the header is absent or names nothing supported, so
    the caller can fall back to its own default.

    This exists because a served page has a different audience from the
    process serving it: the proxy typically runs as a systemd user service,
    whose environment carries ``LANG=C.UTF-8`` regardless of the person's own
    locale. For a browser view, what the browser asks for is the better signal.

    HTTPの ``Accept-Language`` ヘッダーから、対応言語を1つ選んで返す。
    ヘッダーが無い、または対応言語を含まない場合は ``None`` を返し、
    呼び出し側が自前の既定値へフォールバックできるようにする。

    これが必要なのは、配信するページの読み手とプロセス自身のロケールが別物だから
    である。このプロキシは通常systemdユーザーサービスとして動作し、その環境の
    ``LANG`` は利用者本人のロケールと無関係に ``C.UTF-8`` になる。ブラウザ向けの
    表示では、ブラウザ自身が要求する言語の方が信頼できる。
    """
    if not accept_language:
        return None

    # "ja,en-US;q=0.9,en;q=0.8" のように、品質値付きの優先順リストで届く。
    # 品質値が同じ場合は記述順を優先するため、添字を第2キーにする。
    # The header is a priority list with quality values, e.g.
    # "ja,en-US;q=0.9,en;q=0.8". Ties fall back to the written order, hence
    # the index as the secondary key.
    candidates: list[tuple[float, int, str]] = []
    for index, part in enumerate(accept_language.split(",")):
        tag, _, params = part.strip().partition(";")
        if not tag:
            continue
        quality = 1.0
        for param in params.split(";"):
            key, _, value = param.partition("=")
            if key.strip().lower() == "q":
                try:
                    quality = float(value)
                except ValueError:
                    # 壊れた品質値は「指定なし」ではなく「最低」として扱う。
                    # A malformed quality means lowest, not unspecified.
                    quality = 0.0
        if quality > 0:
            candidates.append((-quality, index, tag))

    for _, _, tag in sorted(candidates):
        language = _normalize(tag)
        if language is not None:
            return language
    return None


def detect_language(env: Mapping[str, str] | None = None) -> str:
    """Resolve the display language from environment variables.

    環境変数から表示言語を決定する。

    :param env: Mapping to read instead of :data:`os.environ` (for tests).
        :data:`os.environ` の代わりに参照するマッピング(テスト用)。
    :return: ``"ja"`` or ``"en"``. / ``"ja"`` または ``"en"``。
    """
    source = os.environ if env is None else env
    override = source.get(LANGUAGE_ENV_OVERRIDE)
    if override:
        # An explicit override is authoritative even if it is unknown; an
        # unknown value simply falls back to English.
        # 明示指定は最優先。未知の値だった場合は素直に英語へフォールバックする。
        return _normalize(override) or _DEFAULT_LANGUAGE
    for name in _LOCALE_ENV_NAMES:
        value = source.get(name)
        if not value:
            continue
        language = _normalize(value)
        if language is not None:
            return language
    return _DEFAULT_LANGUAGE


def get_language() -> str:
    """Return the current display language, detecting it once and caching it.

    現在の表示言語を返す(初回のみ判定し、以降はキャッシュを使う)。
    """
    global _language
    if _language is None:
        _language = detect_language()
    return _language


def set_language(language: str | None) -> None:
    """Force the display language, or pass ``None`` to re-detect it.

    表示言語を強制する。``None`` を渡すと次回参照時に再判定する。
    """
    global _language
    if language is None:
        _language = None
    else:
        _language = language if language in _SUPPORTED_LANGUAGES else _DEFAULT_LANGUAGE


def t(key: str, **kwargs: object) -> str:
    """Look up ``key`` in the catalog and format it with ``kwargs``.

    Falls back to English when the current language has no entry, and to the
    key itself when the key is unknown, so a missing translation can never
    crash the CLI.

    カタログから ``key`` を引き、``kwargs`` で整形して返す。
    現在の言語にエントリが無ければ英語に、キー自体が未知ならキー文字列に
    フォールバックするため、翻訳漏れでCLIが落ちることはない。
    """
    entry = _MESSAGES.get(key)
    if entry is None:
        return key
    template = entry.get(get_language()) or entry.get(_DEFAULT_LANGUAGE, key)
    if not kwargs:
        return template
    return template.format(**kwargs)
