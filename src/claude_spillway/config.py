"""Settings models backing the YAML config file and CLI overrides.

YAML設定ファイルとCLI上書きを扱う設定モデル群。
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator

from .networks import parse_allowed_network

_ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

#: Environment variable naming an explicit config file, checked before the
#: OS-standard location. Handy for systemd units and scheduled tasks.
#: OS標準の場所より先に参照される、設定ファイルを明示指定するための環境変数。
#: systemdのunitやタスクスケジューラから指定するのに便利。
CONFIG_ENV_VAR = "CLAUDE_SPILLWAY_CONFIG"

#: File name looked up inside the user config directory.
#: ユーザー設定ディレクトリ内で探されるファイル名。
CONFIG_FILE_NAME = "config.yaml"

#: File ``ollama-login`` saves the ollama.com session cookie (and its expiry)
#: to, inside the user config directory.
#: ``ollama-login`` がollama.comのセッションCookie(と有効期限)を保存するファイル名。
#: ユーザー設定ディレクトリ内に置かれる。
OLLAMA_SESSION_FILE_NAME = "ollama-session.json"


def user_config_dir() -> Path:
    """Return the OS-standard per-user config directory for this tool.

    ``%APPDATA%\\claude-spillway`` on Windows, and
    ``$XDG_CONFIG_HOME/claude-spillway`` (defaulting to ``~/.config``) elsewhere.

    このツール用の、OS標準のユーザー単位設定ディレクトリを返す。
    Windowsでは ``%APPDATA%\\claude-spillway``、それ以外では
    ``$XDG_CONFIG_HOME/claude-spillway`` (既定は ``~/.config``)。
    """
    if os.name == "nt":
        base = os.environ.get("APPDATA")
        # APPDATA is effectively always set on Windows, but fall back to the
        # canonical location rather than raising if it is missing.
        # WindowsではAPPDATAはまず設定されているが、無い場合も例外にせず既定の場所へ倒す。
        root = Path(base) if base else Path.home() / "AppData" / "Roaming"
        return root / "claude-spillway"
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / "claude-spillway"


def default_config_candidates() -> list[Path]:
    """List the config paths searched when ``--config`` is not given, in order.

    ``--config`` が指定されなかった場合に探索する設定ファイルパスを、優先順に返す。
    """
    candidates: list[Path] = []
    from_env = os.environ.get(CONFIG_ENV_VAR)
    if from_env:
        candidates.append(Path(from_env).expanduser())
    candidates.append(user_config_dir() / CONFIG_FILE_NAME)
    return candidates


def resolve_config_path(explicit: Path | None) -> Path | None:
    """Decide which config file to load.

    An explicit ``--config`` wins and is returned even when it does not exist,
    so the caller can warn about a typo instead of silently using defaults.
    ``None`` means no config file was found and built-in defaults apply.

    どの設定ファイルを読み込むかを決定する。
    ``--config`` の明示指定は最優先で、存在しない場合もそのまま返す
    (呼び出し側が「黙ってデフォルトを使う」のではなく警告を出せるようにするため)。
    ``None`` は設定ファイルが見つからず、組み込みのデフォルト値を使うことを意味する。
    """
    if explicit is not None:
        return explicit
    for candidate in default_config_candidates():
        if candidate.exists():
            return candidate
    return None



def _expand_env_vars(value: Any) -> Any:
    """Replace ``${ENV_VAR}`` in config values with the process environment.

    This lets the config file reference an API key instead of embedding it.

    設定値中の ``${ENV_VAR}`` をプロセス環境変数の値で置換する
    (APIキーを設定ファイルに直書きせずに済むようにするため)。
    """
    if isinstance(value, str):

        def _replace(match: re.Match[str]) -> str:
            return os.environ.get(match.group(1), "")

        return _ENV_VAR_PATTERN.sub(_replace, value)
    if isinstance(value, dict):
        return {k: _expand_env_vars(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env_vars(v) for v in value]
    return value


class ListenConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8787
    #: Domain names a browser may open the proxy under, besides IP addresses,
    #: local names and ``host``. See ``_is_trusted_host`` in proxy_app.
    #: IPアドレス・ローカルな名前・``host`` のほかに、ブラウザからプロキシを開くのに
    #: 使えるドメイン名。proxy_app の ``_is_trusted_host`` を参照。
    allowed_hosts: list[str] = Field(default_factory=list)
    #: Machines that may connect: "loopback", "tailscale" or CIDR ranges. Empty
    #: lets everyone in who can reach the port. See networks.py.
    #: 接続してよい相手。"loopback"・"tailscale"・CIDRで書く。空なら、ポートに届く
    #: 相手をすべて受け入れる。networks.py を参照。
    allowed_networks: list[str] = Field(default_factory=list)

    @field_validator("allowed_hosts")
    @classmethod
    def _check_allowed_hosts(cls, entries: list[str]) -> list[str]:
        """Reject entries no ``Host`` header can match, such as URLs and wildcards.

        URLやワイルドカードなど、``Host`` ヘッダーと一致しえない項目を断る。
        """
        for entry in entries:
            if not entry.strip() or any(char in entry for char in "/?#@\\* "):
                raise ValueError(
                    f"{entry!r} is not a domain name; write just the name, such as spillway.example.com"
                )
        return entries

    @field_validator("allowed_networks")
    @classmethod
    def _check_allowed_networks(cls, entries: list[str]) -> list[str]:
        for entry in entries:
            parse_allowed_network(entry)
        return entries


class AnthropicConfig(BaseModel):
    base_url: str = "https://api.anthropic.com"


class OllamaConfig(BaseModel):
    base_url: str = "https://ollama.com"
    api_key: str = ""
    #: Value of the ``__Secure-session`` cookie from a signed-in ollama.com
    #: browser. Since 2026-10 the API-key usage endpoint no longer reports
    #: utilization, so the account's settings page is the only source left.
    #: ブラウザでollama.comにログインした際の ``__Secure-session`` Cookieの値。
    #: 2026-10以降、APIキーで読める使用量エンドポイントは使用率を返さなくなったため、
    #: アカウントの設定ページが唯一の取得元となっている。
    session_cookie: str = ""
    #: Where ``claude-spillway ollama-login`` saves the cookie with its expiry.
    #: Empty means ``<user config dir>/ollama-session.json``. Read on every
    #: fetch, so a refreshed cookie takes effect without a restart. An explicit
    #: ``session_cookie`` wins over this file.
    #: ``claude-spillway ollama-login`` がCookieを有効期限付きで保存するファイル。
    #: 空なら ``<ユーザー設定ディレクトリ>/ollama-session.json``。取得のたびに
    #: 読み直すため、Cookieを更新しても再起動は不要。``session_cookie`` を明示
    #: 指定した場合はそちらが優先される。
    session_file: str = ""
    #: How often to read the settings page, in seconds. Kept well above the
    #: probe interval so the polling looks like a person, not a scraper.
    #: 設定ページを読む間隔(秒)。スクレイピングと見なされないよう、
    #: プローブ間隔よりも十分長くしている。
    usage_page_interval_seconds: float = 120.0

    def session_file_path(self) -> Path:
        """Return where the saved ollama.com session lives.

        保存済みのollama.comセッションの置き場所を返す。
        """
        if self.session_file.strip():
            return Path(self.session_file.strip()).expanduser()
        return user_config_dir() / OLLAMA_SESSION_FILE_NAME


@dataclass(frozen=True)
class OllamaSession:
    """An ollama.com session cookie, with its expiry when known.

    ollama.comのセッションCookie。分かる場合は有効期限も持つ。
    """

    cookie: str
    #: Expiry in epoch seconds. Only a saved session knows it: the cookie value
    #: itself is opaque, and ollama.com never re-sends it with an expiry.
    #: 有効期限(エポック秒)。分かるのは保存済みセッションのみ。Cookieの値は
    #: 不透明で、ollama.comもアクセス時に期限付きで再送してこないため。
    expires: float | None = None
    #: ``"config"`` (ollama.session_cookie) or ``"file"`` (the saved session).
    #: 取得元。``"config"`` (ollama.session_cookie) か ``"file"`` (保存済みファイル)。
    source: str = "config"


def load_ollama_session(config: OllamaConfig) -> OllamaSession | None:
    """Resolve which ollama.com session to use, or ``None`` if there is none.

    An explicit ``session_cookie`` wins; otherwise the saved session file is
    read. An unreadable file counts as no session rather than an error, so the
    proxy keeps routing as if it had none.

    使用するollama.comのセッションを決める。無ければ ``None``。
    ``session_cookie`` の明示指定が優先され、無ければ保存済みファイルを読む。
    読めないファイルはエラーにせず「セッション無し」として扱い、プロキシは
    セッションが無い場合と同じように動き続ける。
    """
    if config.session_cookie.strip():
        return OllamaSession(cookie=config.session_cookie.strip(), source="config")
    path = config.session_file_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    cookie = data.get("cookie")
    if not isinstance(cookie, str) or not cookie.strip():
        return None
    expires = data.get("expires")
    if isinstance(expires, bool) or not isinstance(expires, (int, float)):
        expires = None
    return OllamaSession(cookie=cookie.strip(), expires=float(expires) if expires else None, source="file")


def save_ollama_session(path: Path, cookie: str, expires: float | None) -> None:
    """Write the session file atomically, readable by the owner only.

    The cookie grants more than the API key does (it can manage the account),
    so the file is created with mode 0600 before any secret is written to it.

    セッションファイルを、所有者のみ読める状態でアトミックに書き込む。
    CookieはAPIキーより強い権限を持つ(アカウント操作も可能)ため、秘密を書き込む
    前の段階で 0600 としてファイルを作成する。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"cookie": cookie, "expires": expires, "saved_at": time.time()}, indent=2
    )
    tmp = path.with_name(path.name + ".tmp")
    # 既存の一時ファイルが緩い権限で残っていても引き継がないよう、先に消す。
    # Remove a leftover temp file first so its (possibly looser) mode is not reused.
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(payload + "\n")
    os.replace(tmp, path)


def replace_file_keeping_backup(path: Path, text: str) -> Path | None:
    """Rewrite a file the person owns, keeping a copy of what was there.

    Either file this is used for (this tool's config, Claude Code's settings)
    can hold an API key, so the new file and the copy get the original's
    permissions from the moment they are created. A symlink is followed, so a
    file kept in a dotfiles repository is updated there instead of the link
    being replaced. The write is atomic. Returns the copy's path, or ``None``
    when the file is new.

    利用者のファイルを書き換える。元の内容は控えを残す。
    対象のファイル(このツールの設定、Claude Codeの設定)はどちらもAPIキーを含みうる
    ため、新しいファイルと控えは、作成した時点から元のファイルと同じ権限にする。
    シンボリックリンクは辿る。dotfilesのリポジトリに置いたファイルは、リンクを
    置き換えるのではなくリンク先を更新する。書き込みはアトミックに行う。
    控えのパスを返す(新規作成の場合は ``None``)。
    """

    def create(target: Path, data: bytes, mode: int | None) -> None:
        # 緩い権限で残っている古いファイルを引き継がないよう、先に消す。
        # Remove a leftover first, so its (possibly looser) mode is not reused.
        target.unlink(missing_ok=True)
        fd = os.open(
            target,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
            0o666 if mode is None else mode,
        )
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if mode is not None:
            # umaskで落ちた分を戻す / restore what the umask took away
            os.chmod(target, mode)

    real = Path(os.path.realpath(path))
    real.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    mode: int | None = None
    if real.exists():
        mode = real.stat().st_mode & 0o777
        backup = path.with_name(f"{path.name}.spillway-bak-{time.strftime('%Y%m%d%H%M%S')}")
        create(backup, real.read_bytes(), mode)
    temporary = real.with_name(f"{real.name}.spillway-tmp")
    try:
        create(temporary, text.replace("\n", os.linesep).encode("utf-8"), mode)
        os.replace(temporary, real)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise
    return backup


class QuotaConfig(BaseModel):
    #: Fail over to Ollama once the remaining ratio drops below this percentage.
    #: この残量%%を下回ったらOllamaへフェイルオーバーする
    fallback_threshold_pct: float = 10.0
    #: Switch back to Anthropic at this percentage (hysteresis: prevents flapping).
    #: この残量%%まで回復したらAnthropicへ切り戻す(ヒステリシス。flapping防止)
    recovery_threshold_pct: float = 20.0
    #: Interval between recovery probes while in fallback mode, in seconds.
    #: フォールバック中、Anthropicの回復確認を行う間隔(秒)
    probe_interval_seconds: float = 60.0
    #: max_tokens for the recovery probe (keep it tiny to barely consume quota).
    #: 回復確認プローブに使うmax_tokens(できるだけ小さくしてquota消費を抑える)
    probe_max_tokens: int = 1
    #: Model used by the recovery probe (a lightweight one is recommended).
    #: 回復確認プローブに使うモデル(軽量モデル推奨)
    probe_model: str = "claude-haiku-4-5-20251001"
    #: Poll the OAuth usage endpoint, which reports quota without consuming any.
    #: Subscription (OAuth) auth only; with an API key the proxy falls back to
    #: the rate-limit headers of relayed traffic. Set false to never call it.
    #: quotaを消費せずに残量を取得できるOAuth使用量エンドポイントを利用する。
    #: サブスクリプション(OAuth)認証時のみ有効で、APIキー課金の場合は中継した
    #: レスポンスのヘッダーにフォールバックする。呼びたくない場合はfalseにする。
    use_usage_endpoint: bool = True
    #: Keep each account's last reading (utilization, reset times) on disk and
    #: restore it at startup, so the monitoring views and the launcher have
    #: numbers straight after a restart instead of waiting for every account to
    #: send a request. Only identifiers and readings are written - never a
    #: credential. Windows whose reset time has passed count as replenished.
    #: 各アカウントの直近の観測値(使用率・リセット時刻)をディスクに残し、起動時に
    #: 復元する。再起動の直後から、監視画面と起動ラッパーが数値を持てるようにする
    #: ため(全アカウントのリクエストを待たずに済む)。書き出すのは識別子と観測値
    #: だけで、認証情報は書かない。リセット時刻を過ぎた窓は回復済みとして数える。
    persist_readings: bool = True


class RoutingConfig(BaseModel):
    """How to choose between the backends, and when to refuse to use Ollama.

    どちらのバックエンドを使うか、またOllamaを使わない条件。
    """

    #: anthropic_first = stay on Anthropic until it runs low (the original
    #: behaviour). weekly_balance = while both short windows are comfortable,
    #: prefer whichever side has more of its weekly window left.
    #: anthropic_first = Anthropicが逼迫するまで使い続ける(従来の挙動)。
    #: weekly_balance = 短い窓が両方とも余裕のある間は、週次窓の残量が多い方を
    #: 優先して負荷を分散する。
    #: most_headroom = compare each side by its tightest window (the least left
    #: among the windows there is a reading for) and prefer the roomier side.
    #: most_headroom = 双方を「最も逼迫した窓」(観測できている窓のうち残量が
    #: 最小のもの)で比べ、余裕のある側を優先する。
    policy: str = "anthropic_first"
    #: Model names (fnmatch globs) that are never sent to Ollama by failover:
    #: requests for them keep going to Anthropic even while the account is in
    #: fallback, and Anthropic's own answer - a rate-limit error once the quota
    #: is gone - is what the client sees. For models nothing on Ollama can
    #: stand in for, e.g. ``claude-fable-*``. Empty by default.
    #: フェイルオーバーでOllamaへ送らないモデル名(fnmatchのグロブ)。該当する
    #: リクエストは、アカウントがフォールバック中でもAnthropicへ送り続け、
    #: Anthropic自身の応答(quotaが尽きていればレート制限のエラー)をそのまま
    #: クライアントへ返す。Ollama側に代わりになるものが無いモデル向け
    #: (例: ``claude-fable-*``)。既定は空。
    anthropic_only_models: list[str] = Field(default_factory=list)
    #: Never fail over to Ollama once its own quota drops below this %%.
    #: Ollama側の残量がこの%%を下回ったら、フェイルオーバー先として使わない。
    ollama_min_remaining_pct: float = 5.0
    #: weekly_balance only engages while both short windows hold this much.
    #: weekly_balance は、短い窓が両方ともこの%%以上残っている間だけ働く。
    balance_session_floor_pct: float = 50.0
    #: weekly_balance switches only if the other side is ahead by this much,
    #: which is what stops it oscillating between two near-equal backends.
    #: weekly_balance は相手側がこの%%以上優っている場合のみ切り替える。
    #: 拮抗した2者間で振動するのを防ぐためのヒステリシス。
    balance_margin_pct: float = 10.0
    #: burn_rate_balance: how much to favour Anthropic when comparing the two
    #: sides' ability to serve until their windows reset. 1.0 is neutral; 1.1
    #: means Anthropic needs to be ~9%% worse before traffic moves off it.
    #: burn_rate_balance: 窓のリセットまでにどちらが長く捌けるかを比較する際の
    #: Anthropic側の優先度。1.0なら同等扱い。1.1ならAnthropicが約9%%劣るまで
    #: トラフィックを移さない。
    anthropic_priority_weight: float = 1.1
    #: Consecutive Ollama failures that trigger the reverse failover.
    #: 逆フェイルオーバーを発動させるOllamaの連続失敗回数。
    ollama_failure_threshold: int = 5
    #: The reverse failover only fires if Anthropic's 5h window holds this much.
    #: 逆フェイルオーバーは、Anthropicの5時間窓がこの%%以上残っている場合のみ発動。
    reverse_failover_min_5h_pct: float = 10.0
    #: After a reverse failover, leave Ollama alone for this long.
    #: 逆フェイルオーバー後、この秒数の間はOllamaを使わない。
    reverse_failover_cooldown_seconds: float = 300.0


class ModelMappingRule(BaseModel):
    #: fnmatch-style glob pattern (e.g. "claude-opus-*").
    #: fnmatch形式のグロブパターン(例: "claude-opus-*")
    match: str
    #: Ollama-side model name to use when the pattern matches.
    #: マッチした場合に使うOllama側のモデル名
    target: str


class ModelPickerOverride(BaseModel):
    """Per-model overrides for the rows written into Claude Code's model picker.

    Claude Codeのモデルピッカーへ書き出す行の、モデル単位の上書き設定。
    """

    #: fnmatch-style glob matched against the discovered Ollama model name
    #: (the bare name, without the ``:cloud`` / ``-cloud`` suffix).
    #: 検出されたOllamaのモデル名(``:cloud`` / ``-cloud`` を付ける前の素の名前)に
    #: 対して照合する fnmatch 形式のグロブ。
    match: str
    #: Row title. ``None`` keeps the generated one.
    #: 行のタイトル。``None`` なら自動生成のものを使う。
    label: str | None = None
    #: Row subtitle. ``None`` keeps the generated one.
    #: 行のサブタイトル。``None`` なら自動生成のものを使う。
    description: str | None = None
    #: Anthropic model whose client-side handling Claude Code should apply.
    #: ``None`` keeps :attr:`ModelPickerConfig.behaves_as`.
    #: Claude Codeがクライアント側の扱いを流用するAnthropicモデル。
    #: ``None`` なら :attr:`ModelPickerConfig.behaves_as` を使う。
    behaves_as: str | None = None


class ModelPickerConfig(BaseModel):
    """How ``claude-spillway models --sync-picker`` fills Claude Code's picker.

    It writes the ``modelPicker`` key of Claude Code's settings file, which is
    the only supported way to add a model Claude Code does not ship knowledge
    of to the ``/model`` list. Nothing else in that file is touched.

    ``claude-spillway models --sync-picker`` がClaude Codeのモデルピッカーを
    どう埋めるか。Claude Codeの設定ファイルの ``modelPicker`` キーを書き換える。
    Claude Codeが知らないモデルを ``/model`` の一覧へ出す唯一の手段がこれである。
    同ファイルの他のキーには触れない。
    """

    #: Claude Code settings file to update. ``~`` is expanded.
    #: Project-level settings are ignored by Claude Code for this key, so this
    #: must point at the user (or managed) settings file.
    #: 書き換える対象のClaude Code設定ファイル。``~`` は展開される。
    #: このキーはプロジェクト設定からは読まれないため、ユーザー設定
    #: (またはmanaged設定)のファイルを指す必要がある。
    settings_path: str = "~/.claude/settings.json"
    #: Anthropic model ID whose client-side handling (prompt profile,
    #: capabilities, effort defaults) Claude Code applies to these rows. Without
    #: it a model Claude Code does not know is not offered in the picker at all.
    #: これらの行に対してClaude Codeが流用する、クライアント側の扱い
    #: (プロンプトプロファイル、能力、effort既定値)の元となるAnthropicモデルID。
    #: これが無いとClaude Codeが知らないモデルはピッカーに出てこない。
    behaves_as: str = "claude-sonnet-5"
    #: Row title. ``{model}`` is the name sent to Ollama, ``{base}`` the bare one.
    #: 行のタイトル。``{model}`` はOllamaへ送る名前、``{base}`` は素の名前。
    label_template: str = "{base} (Ollama Cloud)"
    #: Row subtitle, with the same placeholders.
    #: 行のサブタイトル。プレースホルダは同じ。
    description_template: str = "Ollama Cloud \u00b7 routed directly by claude-spillway"
    #: Write ``glm-5.3-flash:cloud`` rather than ``glm-5.3-flash``. Ollama Cloud
    #: accepts both; the suffixed spelling is the one Ollama itself uses for a
    #: cloud-hosted model, so it makes the picker row unambiguous.
    #: ``glm-5.3-flash`` ではなく ``glm-5.3-flash:cloud`` と書き出す。Ollama Cloudは
    #: どちらも受け付けるが、サフィックス付きの方がOllama自身がクラウド実行の
    #: モデルを指すときの表記であり、ピッカー上の見分けが付きやすい。
    use_cloud_suffix: bool = True
    #: Hide the built-in Claude lineup from the picker. Almost never wanted:
    #: the point of this proxy is to have both sides available.
    #: 組み込みのClaudeモデル一覧をピッカーから隠す。このプロキシは両者を
    #: 使い分けるためのものなので、通常は有効にしない。
    replace_built_in_options: bool = False
    #: fnmatch patterns limiting which discovered models get a row. Empty = all.
    #: 行を作るモデルを絞り込む fnmatch パターン。空ならすべて。
    include: list[str] = Field(default_factory=list)
    #: fnmatch patterns excluded even when they match :attr:`include`.
    #: :attr:`include` に一致しても除外する fnmatch パターン。
    exclude: list[str] = Field(default_factory=list)
    #: fnmatch patterns whose rows get Claude Code's ``[1m]`` marker, telling it
    #: to manage a 1M-token context rather than the 200k it assumes from
    #: :attr:`behaves_as`. The proxy strips the marker again before the request
    #: leaves for Ollama. This is an assertion about the model, not something
    #: the listing reports, so it is empty by default: claiming a window the
    #: model does not have makes Claude Code overfill the context instead of
    #: compacting, and the request fails at Ollama.
    #: 行に対してClaude Codeの ``[1m]`` 印を付ける fnmatch パターン。
    #: :attr:`behaves_as` から推定される200kではなく、1Mトークンのコンテキストとして
    #: 管理させる。印はOllamaへ送出する直前にプロキシ側で取り除かれる。
    #: これはモデルに対する主張であって一覧から得られる情報ではないため、既定は空。
    #: 実際には無い窓長を主張すると、Claude Codeが圧縮せずにコンテキストを詰め込み、
    #: Ollama側でリクエストが失敗する。
    extended_context: list[str] = Field(default_factory=list)
    overrides: list[ModelPickerOverride] = Field(default_factory=list)


class DirectModelsConfig(BaseModel):
    """Routing for model names that only exist on Ollama Cloud.

    Failover routes by quota; this routes by name. When Claude Code asks for a
    model Anthropic has never heard of but Ollama Cloud serves, relaying it to
    Anthropic can only ever produce a 404 - which is exactly the "model not
    found" Claude Code reports when such a name is selected. Sending it straight
    to Ollama instead makes the name usable, and makes it stay usable while
    Anthropic quota is perfectly healthy.

    Ollama Cloudにしか存在しないモデル名のルーティング。
    フェイルオーバーがquotaで行き先を決めるのに対し、こちらは名前で決める。
    Anthropicが知らずOllama Cloudにあるモデルを指定された場合、Anthropicへ
    中継しても404にしかならない(Claude Codeが「モデルが見つからない」と
    報告するのはまさにこれ)。Ollamaへ直接送ることで、その名前が使えるようになり、
    かつAnthropicのquotaに余裕がある間も使い続けられる。
    """

    #: Route a request straight to Ollama when its model name is one of
    #: Ollama Cloud's, regardless of quota. ``false`` restores the pure
    #: quota-driven behaviour.
    #: モデル名がOllama Cloudのものであれば、quotaの状態に関わらずOllamaへ
    #: 直接送る。``false`` にすると純粋にquota駆動の従来動作に戻る。
    enabled: bool = True
    #: Learn the model names from Ollama Cloud itself instead of listing them
    #: by hand. The listing is a plain read and is not counted as a request.
    #: モデル名を手で列挙する代わりにOllama Cloud自身から取得する。
    #: 一覧取得は単なる読み取りで、リクエスト数には計上されない。
    discover: bool = True
    #: How often to refresh that listing, in seconds.
    #: 一覧を取り直す間隔(秒)。
    refresh_interval_seconds: float = 3600.0
    #: Names treated as direct in addition to (or instead of) the discovered
    #: ones - for a model the listing does not report.
    #: 取得した一覧に加えて(あるいは代わりに)直結対象として扱う名前。
    #: 一覧に出ないモデルを使いたい場合に指定する。
    extra: list[str] = Field(default_factory=list)
    #: Claude Code asks Anthropic to count tokens for whatever model is
    #: selected, and Anthropic 404s on a name it does not know - which would
    #: leave the context meter blind. For a direct-routed model the request is
    #: relayed with the model swapped for this one, giving an approximate count
    #: from a different tokenizer rather than nothing at all. Ollama is never
    #: asked, because its compatibility shim is unstable for this endpoint
    #: (ollama/ollama#13949). Set to "" to relay the request untouched.
    #: Claude Codeは選択中のモデル名でAnthropicにトークン数を問い合わせるが、
    #: Anthropicは知らない名前には404を返し、コンテキスト残量の表示が盲目になる。
    #: 直結対象のモデルの場合、モデル名をこの値へ差し替えて中継し、別の
    #: トークナイザによる概算を得る(何も得られないよりはまし)。Ollamaへは投げない。
    #: このエンドポイントに対して互換シムが不安定なため(ollama/ollama#13949)。
    #: "" にすると一切書き換えずそのまま中継する。
    count_tokens_stand_in: str = "claude-sonnet-5"
    picker: ModelPickerConfig = Field(default_factory=ModelPickerConfig)


class ModelMappingConfig(BaseModel):
    #: Fallback used when no rule matches.
    #: どのルールにもマッチしなかった場合のデフォルト
    default: str = "gpt-oss:120b"
    rules: list[ModelMappingRule] = Field(default_factory=list)

    def resolve(self, requested_model: str) -> str:
        """Map an Anthropic model name to the Ollama-side model name.

        Anthropicのモデル名からOllama側のモデル名を決定する。
        """
        for rule in self.rules:
            if fnmatch.fnmatch(requested_model, rule.match):
                return rule.target
        return self.default


class AccountProfile(BaseModel):
    """One Claude account the launcher may start Claude Code under.

    起動ラッパーがClaude Codeを起動する際に選べる、1つのClaudeアカウント。
    """

    #: Name shown in the dashboard and used to refer to the account.
    #: ダッシュボードに表示し、アカウントの指定にも使う名前。
    name: str
    #: The account's Claude Code config directory (``CLAUDE_CONFIG_DIR``), i.e.
    #: where that account is signed in. ``~`` is expanded.
    #: このアカウントのClaude Code設定ディレクトリ(``CLAUDE_CONFIG_DIR``)。
    #: そのアカウントでサインインしてある場所を指す。``~`` は展開される。
    config_dir: str
    #: Organization the account is billed to, used to match it against the
    #: accounts the proxy has seen. Read from ``config_dir`` when omitted;
    #: needed only where that fails (credentials kept in the OS keychain).
    #: アカウントが計上される組織。プロキシが見たアカウントとの照合に使う。
    #: 省略時は ``config_dir`` から読む。読めない環境(認証情報をOSの
    #: キーチェーンに置く場合)でのみ指定が必要。
    organization_id: str | None = None
    #: The account's UUID, to tell apart two accounts in the same organization.
    #: アカウントのUUID。同じ組織内の2つのアカウントを区別する場合に指定する。
    account_uuid: str | None = None
    #: Directories (fnmatch globs, ``~`` expanded) whose sessions always use
    #: this account. A directory matches when it or any parent matches.
    #: 常にこのアカウントを使うディレクトリ(fnmatchのグロブ、``~`` は展開)。
    #: そのディレクトリ自身か、いずれかの親が一致すれば該当する。
    projects: list[str] = Field(default_factory=list)
    #: Set aside for now (``claude-spillway account freeze``): the launcher
    #: never chooses it, a pin or ``projects`` entry naming it is passed over,
    #: and the proxy stops checking its quota and leaves it off the status.
    #: The profile, its sign-in and its pins are all kept, so ``account
    #: unfreeze`` puts it straight back.
    #: 一時的に使わない(``claude-spillway account freeze``)。起動ラッパーは選ばず、
    #: このアカウントを指す固定や ``projects`` は無視する。プロキシはquotaの確認を
    #: やめ、ステータスにも載せない。プロファイル・サインイン・固定はすべて残すので、
    #: ``account unfreeze`` でそのまま元に戻る。
    frozen: bool = False


class AccountsConfig(BaseModel):
    """The Claude accounts ``claude-spillway-launch`` chooses between.

    Empty by default, in which case the launcher changes nothing.

    ``claude-spillway-launch`` が選択肢とするClaudeアカウント。
    既定では空で、その場合ラッパーは何も変えない。
    """

    profiles: list[AccountProfile] = Field(default_factory=list)
    #: How to choose when nothing pins the session to an account.
    #: most_remaining = the account with the most quota left; first = always
    #: the first profile.
    #: どのアカウントにも固定されていないセッションの選び方。
    #: most_remaining = 残量が最も多いアカウント。first = 常に先頭のプロファイル。
    selection: str = "most_remaining"
    #: With most_remaining, an earlier profile is still preferred while it is
    #: within this many points of the best one - so the list order is the
    #: preference, and small differences do not scatter sessions.
    #: most_remaining のとき、最良のアカウントとの差がこのポイント以内なら、
    #: 先に書いたプロファイルを選ぶ。並び順が優先順位になり、わずかな差で
    #: セッションが散らばらない。
    prefer_margin_pct: float = 10.0
    #: With most_remaining, how long a directory keeps the account that was
    #: chosen for it, in minutes. Claude Code's editor extensions start several
    #: processes per window, and re-choosing for each could put one window on
    #: two accounts. The choice is dropped early if that account runs low
    #: (below prefer_margin_pct). 0 chooses afresh every time.
    #: most_remaining のとき、あるディレクトリに対して選んだアカウントを使い続ける
    #: 時間(分)。Claude Codeのエディタ拡張機能は1ウィンドウで複数のプロセスを
    #: 起動するため、そのたびに選び直すと、1つのウィンドウが2つのアカウントに
    #: またがりうる。そのアカウントの残量が少なくなれば(prefer_margin_pct 未満)、
    #: 期限前でも選び直す。0 なら毎回選び直す。
    sticky_minutes: float = 300.0
    #: With most_remaining, count the Fable-only weekly allowance as one of an
    #: account's windows: an account is as roomy as its tightest window, and
    #: for someone working mostly in Fable that is often the Fable allowance.
    #: Set false when Fable is not what you use, so a spent Fable allowance
    #: does not steer sessions away from an account that is otherwise fine.
    #: most_remaining のとき、Fableだけの週次枠もアカウントの窓の1つとして数える。
    #: アカウントの余裕は最も逼迫した窓で決まり、主にFableを使う場合はそれが
    #: Fableの枠であることが多い。Fableを使わないなら false にする。使い切った
    #: Fableの枠のせいで、他は余裕のあるアカウントが避けられるのを防ぐため。
    consider_fable: bool = True

    def active_profiles(self) -> list[AccountProfile]:
        """The profiles that are not frozen, in their configured order.

        凍結されていないプロファイルを、設定に書いた順で返す。
        """
        return [profile for profile in self.profiles if not profile.frozen]


class Settings(BaseModel):
    listen: ListenConfig = Field(default_factory=ListenConfig)
    anthropic: AnthropicConfig = Field(default_factory=AnthropicConfig)
    ollama: OllamaConfig = Field(default_factory=OllamaConfig)
    quota: QuotaConfig = Field(default_factory=QuotaConfig)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    model_mapping: ModelMappingConfig = Field(default_factory=ModelMappingConfig)
    direct_models: DirectModelsConfig = Field(default_factory=DirectModelsConfig)
    accounts: AccountsConfig = Field(default_factory=AccountsConfig)
    log_level: str = "INFO"

    @classmethod
    def load(cls, config_path: Path | None) -> Settings:
        """Build :class:`Settings` from a YAML file, or from defaults alone.

        A missing or unspecified path is not an error: every field has a default.

        YAMLファイルを読み込んで :class:`Settings` を構築する。
        ファイル未指定/未存在時はエラーとせず、デフォルト値のみで構築する。
        """
        data: dict[str, Any] = {}
        if config_path is not None and config_path.exists():
            with config_path.open("r", encoding="utf-8") as f:
                loaded = yaml.safe_load(f)
                if loaded:
                    data = loaded
        data = _expand_env_vars(data)
        return cls.model_validate(data)
