"""Choose which Claude account a new Claude Code session runs under.

The proxy tracks each account's quota but never swaps the credential on a
request: a session belongs to the account its Claude Code is signed in to. What
can be chosen is which sign-in a *new* session starts with, and Claude Code
already has a switch for that - ``CLAUDE_CONFIG_DIR``. The launcher here sets
it and then gets out of the way by ``exec``-ing the real ``claude``. It reads
no token and edits nothing inside the profiles.

新しいClaude Codeセッションを、どのClaudeアカウントで動かすかを選ぶモジュール。
プロキシは各アカウントのquotaを追跡するが、リクエストの認証情報を差し替えることは
しない。セッションは、そのClaude Codeがサインインしているアカウントのものである。
選べるのは「新しいセッションをどのサインインで始めるか」であり、そのための切替は
Claude Code自身が持っている(``CLAUDE_CONFIG_DIR``)。ここの起動ラッパーはそれを
設定し、本物の ``claude`` を ``exec`` して退く。トークンは読まず、プロファイルの
中身も書き換えない。
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from .config import AccountProfile, AccountsConfig, Settings, resolve_config_path
from .login import user_data_dir

#: Names the account for one session, overriding every other rule.
#: そのセッションだけのアカウント指定。他のすべての規則より優先される。
ACCOUNT_ENV_VAR = "CLAUDE_SPILLWAY_ACCOUNT"

#: Claude Code's own switch for where its settings and sign-in live.
#: 設定とサインインの置き場所を決める、Claude Code自身の切替。
CONFIG_DIR_ENV_VAR = "CLAUDE_CONFIG_DIR"

#: Environment variables that hand Claude Code a credential directly. Each one
#: outranks the sign-in stored in a config directory, so while one is set every
#: profile runs as the same account, whatever ``CLAUDE_CONFIG_DIR`` says.
#: Claude Codeへ認証情報を直接渡す環境変数。いずれも設定ディレクトリに保存された
#: サインインより優先されるため、設定されている間は ``CLAUDE_CONFIG_DIR`` が
#: 何であれ、すべてのプロファイルが同じアカウントで動いてしまう。
CREDENTIAL_ENV_VARS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")

#: File holding the per-directory pins made by ``claude-spillway account pin``.
#: ``claude-spillway account pin`` によるディレクトリ単位の固定を保存するファイル。
PINS_FILE_NAME = "account-pins.json"

#: File remembering which account was last chosen by quota for each directory.
#: ディレクトリごとに、残量で最後に選んだアカウントを覚えておくファイル。
RECENT_FILE_NAME = "account-recent.json"

#: File the launcher appends each decision to.
#: 起動ラッパーが判断のたびに1行ずつ追記するログファイル。
LAUNCH_LOG_FILE_NAME = "launch.log"

#: How long the launcher waits for the proxy's status before giving up on it.
#: Kept short: this sits in front of every Claude Code start.
#: 起動ラッパーがプロキシのステータスを待つ時間。Claude Codeの起動のたびに
#: 手前で走るため、短くしてある。
_STATUS_TIMEOUT_SECONDS = 1.5

_logger = logging.getLogger("claude_spillway.profiles")


@dataclass(frozen=True)
class Choice:
    """The outcome of choosing an account: which profile, and why.

    ``profile`` is ``None`` when the launcher should leave things as they are.

    アカウント選択の結果。どのプロファイルか、およびその理由。
    ラッパーが何も変えるべきでない場合、``profile`` は ``None``。
    """

    profile: AccountProfile | None
    #: One of: not_configured, all_frozen, env, config_dir_set, pin, project,
    #: first, proxy_unreachable, most_remaining, sticky.
    #: not_configured / all_frozen / env / config_dir_set / pin / project /
    #: first / proxy_unreachable / most_remaining / sticky のいずれか。
    reason: str
    #: Remaining ratio (0-1) per profile name, when quota was consulted.
    #: ``None`` for an account the proxy has no reading for.
    #: quotaを参照した場合の、プロファイル名ごとの残量(0〜1)。
    #: プロキシが観測値を持たないアカウントは ``None``。
    remaining: dict[str, float | None] | None = None
    #: Credential environment variables left out of the launch so that the
    #: chosen profile's own sign-in is the one used.
    #: 選んだプロファイル自身のサインインが使われるよう、起動時に外した
    #: 認証情報の環境変数。
    dropped_env: tuple[str, ...] = ()
    #: A frozen account that a pin or ``projects`` entry pointed at, and that
    #: was passed over for this choice.
    #: 固定や ``projects`` が指していたが、凍結中のため使わなかったアカウント。
    passed_over: str | None = None


# ----------------------------------------------------------------------
# プロファイルの識別 / identifying a profile
# ----------------------------------------------------------------------


def expand_dir(path: str) -> Path:
    """Expand ``~`` in a configured directory.

    設定されたディレクトリの ``~`` を展開する。
    """
    return Path(os.path.expanduser(path))


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def profile_identity(profile: AccountProfile) -> tuple[str | None, str | None]:
    """Return ``(account_uuid, organization_id)`` for a profile.

    Values given in the config win. Otherwise they are read from the profile:
    ``oauthAccount`` in its ``.claude.json``, then the ``organizationUuid`` key
    of its ``.credentials.json``. From that second file only this one key is
    looked at - it names an organization and is not a credential.

    プロファイルの ``(アカウントUUID, 組織ID)`` を返す。
    設定に書かれた値を優先する。無ければプロファイルから読む。まず ``.claude.json``
    の ``oauthAccount``、次に ``.credentials.json`` の ``organizationUuid`` キー。
    後者のファイルから参照するのはこのキー1つだけである(組織を示す値であり、
    認証情報ではない)。
    """
    account_uuid = profile.account_uuid
    organization_id = profile.organization_id
    if account_uuid and organization_id:
        return account_uuid, organization_id

    directory = expand_dir(profile.config_dir)
    oauth_account = _read_json(directory / ".claude.json").get("oauthAccount")
    if isinstance(oauth_account, dict):
        account_uuid = account_uuid or _text(oauth_account.get("accountUuid"))
        organization_id = organization_id or _text(oauth_account.get("organizationUuid"))
    if not organization_id:
        organization_id = _text(
            _read_json(directory / ".credentials.json").get("organizationUuid")
        )
    return account_uuid, organization_id


def has_stored_sign_in(profile: AccountProfile) -> bool:
    """Whether the profile's config directory holds a usable Claude sign-in of its own.

    A ``claudeAiOauth`` entry alone is not enough. A profile that is run on a
    credential from the environment (``CLAUDE_CODE_OAUTH_TOKEN``) still gets
    such an entry written into it, but one with no refresh token - a husk that
    cannot sign anything in. Taking that for a sign-in and dropping the
    environment credential leaves the profile with no working credential at
    all. So a refresh token must be there; only whether it is present is
    checked, its value is not used. Where the sign-in lives elsewhere (the
    macOS keychain) this is ``False``.

    プロファイルの設定ディレクトリが、使えるClaudeのサインインを自前で持っているかどうか。
    ``claudeAiOauth`` があるだけでは足りない。環境変数の認証情報
    (``CLAUDE_CODE_OAUTH_TOKEN``)で動かしているプロファイルにもこの項目は書き込まれるが、
    更新用トークンを持たない抜け殻であり、それ単体ではサインインできない。これを
    サインインとみなして環境変数の認証情報を外すと、そのプロファイルは有効な認証情報を
    1つも持たなくなる。そのため更新用トークンがあることを条件にする。見るのは有無だけで、
    値は使わない。サインインが別の場所にある環境(macOSのキーチェーン)では ``False`` になる。
    """
    credentials = _read_json(expand_dir(profile.config_dir) / ".credentials.json")
    oauth = credentials.get("claudeAiOauth")
    return isinstance(oauth, dict) and bool(oauth.get("refreshToken"))


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def match_tracked_account(
    profile: AccountProfile, tracked: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Find the account in the proxy's status that a profile corresponds to.

    Matched by organization, and additionally by account UUID where both sides
    know one.

    プロキシのステータスに載っているアカウントのうち、プロファイルに対応するものを探す。
    組織で照合し、双方がアカウントUUIDを知っている場合はそれも一致を求める。
    """
    account_uuid, organization_id = profile_identity(profile)
    for account in tracked:
        if identity_matches(account_uuid, organization_id, account):
            return account
    return None


def identity_matches(
    account_uuid: str | None, organization_id: str | None, tracked: Mapping[str, Any]
) -> bool:
    """Whether one tracked account has a profile's ``(account UUID, organization)``.

    Matched by organization, and additionally by account UUID where both sides
    know one; by UUID alone when the profile's organization is unknown.

    追跡中のアカウント1つが、プロファイルの ``(アカウントUUID, 組織)`` と一致するか。
    組織で照合し、双方がUUIDを知っていればそれも一致を求める。プロファイルの
    組織が不明な場合はUUIDだけで照合する。
    """
    if organization_id and tracked.get("organization_id") == organization_id:
        theirs = tracked.get("account_uuid")
        return not (account_uuid and theirs and account_uuid != theirs)
    return bool(not organization_id and account_uuid and tracked.get("account_uuid") == account_uuid)


def profile_names_by_account(
    accounts: AccountsConfig, tracked: list[dict[str, Any]]
) -> dict[str, str]:
    """Map each tracked account's ``id`` to the name of its profile.

    追跡中の各アカウントの ``id`` を、対応するプロファイルの名前に対応付ける。
    """
    names: dict[str, str] = {}
    for profile in accounts.profiles:
        account = match_tracked_account(profile, tracked)
        if account is not None and isinstance(account.get("id"), str):
            names.setdefault(account["id"], profile.name)
    return names


# ----------------------------------------------------------------------
# 残量 / remaining quota
# ----------------------------------------------------------------------


#: The windows an account's headroom is made of, as ``(name, utilization key,
#: reset key)`` in the status payload.
#: アカウントの余裕を構成する窓。ステータス上の ``(名前, 使用率のキー, リセット時刻のキー)``。
_WINDOWS = (
    ("5h", "utilization_5h", "reset_5h"),
    ("7d", "utilization_7d", "reset_7d"),
    ("fable", "utilization_7d_fable", "reset_7d_fable"),
)


def window_remaining(
    anthropic: Mapping[str, Any], now: float | None = None
) -> dict[str, float | None]:
    """How much of each window is left right now: ``{"5h", "7d", "fable"}``.

    ``None`` marks a window the proxy has no reading for. A reading can be old
    - an account nobody is using stops being refreshed once its stashed token
    expires, and the Fable allowance is only refreshed by Fable requests. A
    window whose reset time has passed since then is full again whatever the
    stale number says, so it counts as full.

    各窓が今どれだけ残っているかを ``{"5h", "7d", "fable"}`` で返す。
    プロキシが観測値を持たない窓は ``None``。観測値は古いことがある(使われていない
    アカウントは、控えたトークンが失効すると更新が止まる。Fableの枠はFableへの
    リクエストでしか更新されない)。その後にリセット時刻を過ぎた窓は、古い数値が
    何であれ満タンに戻っているので、満タンとして数える。
    """
    now = time.time() if now is None else now
    result: dict[str, float | None] = {}
    for name, used_key, reset_key in _WINDOWS:
        used = anthropic.get(used_key)
        if not isinstance(used, (int, float)):
            result[name] = None
            continue
        reset = anthropic.get(reset_key)
        if isinstance(reset, (int, float)) and reset <= now:
            result[name] = 1.0
        else:
            result[name] = max(0.0, min(1.0, 1.0 - float(used)))
    return result


def effective_remaining(
    anthropic: Mapping[str, Any], now: float | None = None, *, include_fable: bool = True
) -> float | None:
    """An account's headroom right now: its tightest window, or ``None`` if unknown.

    An account can only be used as far as whichever window runs out first, so
    the smallest of the 5-hour, weekly and (unless ``include_fable`` is false)
    Fable-only headroom is what it has to offer. Windows without a reading are
    left out rather than guessed at.

    アカウントの今の余裕を返す。最も逼迫した窓の残量であり、不明なら ``None``。
    アカウントは、最初に尽きる窓までしか使えない。そのため、5時間枠・週次枠・
    (``include_fable`` が偽でなければ)Fableの枠の残量のうち最小のものが、その
    アカウントの余裕である。観測値の無い窓は、推測せず計算から外す。
    """
    windows = [
        value
        for name, value in window_remaining(anthropic, now).items()
        if value is not None and (include_fable or name != "fable")
    ]
    if windows:
        return min(windows)
    fallback = anthropic.get("remaining_ratio")
    return float(fallback) if isinstance(fallback, (int, float)) else None


# ----------------------------------------------------------------------
# ディレクトリ単位の固定 / per-directory pins
# ----------------------------------------------------------------------


def pins_path() -> Path:
    """Where the per-directory pins are kept.

    ディレクトリ単位の固定の保存先。
    """
    return user_data_dir() / PINS_FILE_NAME


def load_pins(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Read the pins: ``{directory: {"account": name, "once": bool}}``.

    固定を読む。形は ``{ディレクトリ: {"account": 名前, "once": 真偽}}``。
    """
    pins = _read_json(path or pins_path()).get("pins")
    if not isinstance(pins, dict):
        return {}
    return {
        directory: pin
        for directory, pin in pins.items()
        if isinstance(pin, dict) and isinstance(pin.get("account"), str)
    }


def save_pins(pins: dict[str, dict[str, Any]], path: Path | None = None) -> None:
    """Write the pins back, replacing the file in one step.

    固定を書き戻す。ファイルは一度に置き換える。
    """
    target = path or pins_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    # 一時ファイルに書いてから置き換える。書きかけのファイルを別の起動が読まないため。
    # Write aside and rename, so another launch never reads a half-written file.
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(json.dumps({"pins": pins}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, target)


def set_pin(directory: Path, account: str, *, once: bool = False, path: Path | None = None) -> None:
    """Pin sessions started in ``directory`` (or below it) to ``account``.

    ``directory`` (とその配下)で始めるセッションを ``account`` に固定する。
    """
    pins = load_pins(path)
    pins[str(directory.resolve())] = {"account": account, "once": once}
    save_pins(pins, path)


def clear_pin(directory: Path, path: Path | None = None) -> bool:
    """Remove the pin on exactly ``directory``. Returns whether there was one.

    ``directory`` そのものに対する固定を外す。固定があったかどうかを返す。
    """
    pins = load_pins(path)
    if pins.pop(str(directory.resolve()), None) is None:
        return False
    save_pins(pins, path)
    return True


def recent_path() -> Path:
    """Where the recent quota-based choices are kept.

    残量による直近の選択の保存先。
    """
    return user_data_dir() / RECENT_FILE_NAME


def load_recent(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Read the recent choices: ``{directory: {"account": name, "at": epoch}}``.

    直近の選択を読む。形は ``{ディレクトリ: {"account": 名前, "at": エポック秒}}``。
    """
    recent = _read_json(path or recent_path()).get("recent")
    if not isinstance(recent, dict):
        return {}
    return {
        directory: entry
        for directory, entry in recent.items()
        if isinstance(entry, dict)
        and isinstance(entry.get("account"), str)
        and isinstance(entry.get("at"), (int, float))
    }


def remember_choice(
    directory: Path, account: str, keep_seconds: float, path: Path | None = None
) -> None:
    """Record that ``account`` was just chosen by quota for ``directory``.

    Entries older than ``keep_seconds`` are dropped on the way, so the file
    does not grow with every directory ever visited.

    ``directory`` に対して ``account`` を残量で選んだことを記録する。
    ``keep_seconds`` より古い記録はここで捨てる(訪れたディレクトリの数だけ
    ファイルが膨らみ続けないようにするため)。
    """
    target = path or recent_path()
    now = time.time()
    recent = {
        key: entry for key, entry in load_recent(target).items() if now - entry["at"] < keep_seconds
    }
    recent[str(directory.resolve())] = {"account": account, "at": now}
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(json.dumps({"recent": recent}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, target)


def _ancestors(directory: Path) -> list[str]:
    """``directory`` and its parents, nearest first.

    ``directory`` とその親を、近い順に返す。
    """
    resolved = directory.resolve()
    return [str(resolved), *(str(parent) for parent in resolved.parents)]


def find_pin(
    directory: Path, pins: Mapping[str, Mapping[str, Any]]
) -> tuple[str, Mapping[str, Any]] | None:
    """Return the nearest pin covering ``directory`` as ``(pinned_dir, pin)``.

    ``directory`` に効く最も近い固定を ``(固定したディレクトリ, 固定)`` で返す。
    """
    for ancestor in _ancestors(directory):
        if ancestor in pins:
            return ancestor, pins[ancestor]
    return None


def find_project_profile(directory: Path, accounts: AccountsConfig) -> AccountProfile | None:
    """Return the profile whose ``projects`` cover ``directory``, most specific first.

    Frozen profiles are left out: their ``projects`` do not apply while frozen.

    ``projects`` が ``directory`` に該当するプロファイルを返す。複数あれば、
    より深いディレクトリに一致したものを優先する。凍結中のプロファイルは除く
    (凍結している間、その ``projects`` は効かない)。
    """
    return _match_projects(directory, accounts.active_profiles())


def _match_projects(directory: Path, candidates: list[AccountProfile]) -> AccountProfile | None:
    """The first of ``candidates`` whose ``projects`` cover ``directory``, nearest match first.

    ``candidates`` のうち ``projects`` が ``directory`` に該当するものを、近い一致を優先して返す。
    """
    for ancestor in _ancestors(directory):
        for profile in candidates:
            for pattern in profile.projects:
                if fnmatch.fnmatchcase(ancestor, os.path.expanduser(pattern).rstrip("/") or "/"):
                    return profile
    return None


# ----------------------------------------------------------------------
# プロファイルの追加 / adding a profile
# ----------------------------------------------------------------------

#: Where a new profile's config directory goes when none is given.
#: 設定ディレクトリを指定しなかった場合に、新しいプロファイルを置く場所。
DEFAULT_PROFILES_ROOT = "~/.claude-profiles"

#: Claude Code's own default config directory - the account already in use.
#: Claude Code自身の既定の設定ディレクトリ(既に使っているアカウント)。
DEFAULT_MAIN_CONFIG_DIR = "~/.claude"

#: Name given to that account when it is written to the config for the first time.
#: そのアカウントを初めて設定へ書き出すときに付ける名前。
DEFAULT_MAIN_NAME = "default"

#: What a new profile shares with the main config directory, by symlink:
#: conversation history, plugins, instructions and settings. The sign-in
#: (``.credentials.json``) and the per-account state (``.claude.json``) are
#: deliberately absent - sharing those would make the two accounts one.
#: 新しいプロファイルがメインの設定ディレクトリとシンボリックリンクで共有するもの。
#: 会話履歴、プラグイン、指示、設定。サインイン(``.credentials.json``)と
#: アカウントごとの状態(``.claude.json``)は意図して含めていない。共有すると
#: 2つのアカウントが1つになってしまうため。
SHARED_ENTRIES = ("projects", "plugins", "CLAUDE.md", "settings.json", "settings.local.json")

#: Account names are restricted so they are safe in YAML, paths and env values.
#: アカウント名は、YAML・パス・環境変数の値として安全な文字に限る。
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class ConfigEditError(ValueError):
    """The config file could not be edited safely; nothing was written.

    設定ファイルを安全に編集できなかった。何も書き込んでいない。
    """


def valid_account_name(name: str) -> bool:
    """Whether ``name`` can be used as an account name.

    ``name`` をアカウント名として使えるかどうか。
    """
    return bool(_NAME_RE.match(name))


def abbreviate_home(path: Path) -> str:
    """Write a path the way a person would in a config file: ``~/...`` under home.

    設定ファイルに人が書くような形でパスを表す。ホーム配下は ``~/...`` にする。
    """
    expanded = Path(os.path.expanduser(str(path)))
    try:
        return "~/" + expanded.relative_to(Path.home()).as_posix()
    except ValueError:
        return str(expanded)


def share_with_main(profile_dir: Path, main_dir: Path) -> tuple[list[str], list[str]]:
    """Symlink :data:`SHARED_ENTRIES` from ``main_dir`` into ``profile_dir``.

    Only what exists in ``main_dir`` and is not already present in
    ``profile_dir`` is linked, so nothing is ever overwritten. Returns
    ``(linked, left_alone)``, the second being entries the profile already had.

    :data:`SHARED_ENTRIES` を ``main_dir`` から ``profile_dir`` へシンボリックリンクする。
    リンクするのは、``main_dir`` に存在し、かつ ``profile_dir`` にまだ無いものだけで、
    何かを上書きすることはない。``(リンクしたもの, 触れなかったもの)`` を返す。
    後者はプロファイルが既に持っていた項目。
    """
    linked: list[str] = []
    left_alone: list[str] = []
    for entry in SHARED_ENTRIES:
        source = main_dir / entry
        target = profile_dir / entry
        if not source.exists():
            continue
        if target.exists() or target.is_symlink():
            left_alone.append(entry)
            continue
        target.symlink_to(source, target_is_directory=source.is_dir())
        linked.append(entry)
    return linked, left_alone


def _yaml_scalar(value: str) -> str:
    """Render a string as a YAML scalar, quoting it only when it has to be.

    文字列をYAMLのスカラーとして書く。必要な場合に限って引用符で囲む。
    """
    try:
        plain_ok = yaml.safe_load(f"key: {value}") == {"key": value}
    except yaml.YAMLError:
        plain_ok = False
    return value if plain_ok else json.dumps(value, ensure_ascii=False)


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_content(line: str) -> bool:
    """Whether a line carries YAML content (not blank, not a comment).

    行がYAMLの内容を持つか(空行でもコメントでもないか)。
    """
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")


def add_profiles_to_config_text(text: str, entries: list[tuple[str, str]]) -> str:
    """Return ``text`` with ``(name, config_dir)`` profiles added under ``accounts.profiles``.

    The file is edited as text rather than re-serialized, because the config is
    a heavily commented file and a YAML round trip would throw every comment
    away. The result is parsed back and checked before it is returned; anything
    this cannot edit with confidence raises :class:`ConfigEditError` instead of
    guessing.

    ``text`` の ``accounts.profiles`` に ``(名前, 設定ディレクトリ)`` のプロファイルを
    追加したものを返す。YAMLとして読み書きし直すのではなく、テキストとして編集する。
    設定ファイルにはコメントが多く、YAMLの往復ではそれがすべて消えてしまうため。
    結果は返す前に読み直して検証する。確信を持って編集できない形の場合は、
    推測せず :class:`ConfigEditError` を送出する。
    """
    lines = text.splitlines()

    def items(indent: int) -> list[str]:
        pad = " " * indent
        rendered: list[str] = []
        for name, config_dir in entries:
            rendered.append(f"{pad}- name: {_yaml_scalar(name)}")
            rendered.append(f"{pad}  config_dir: {_yaml_scalar(config_dir)}")
        return rendered

    block_header = re.compile(r"^accounts\s*:\s*(#.*)?$")
    top = next((i for i, line in enumerate(lines) if block_header.match(line)), None)
    if top is None:
        if re.search(r"^accounts\s*:", text, re.MULTILINE):
            # ``accounts: {...}`` のような1行形式。安全に差し込めない。
            # An inline ``accounts: {...}``: not something to splice into.
            raise ConfigEditError("the accounts section is written inline; edit it by hand")
        # 節が無い: 末尾に新しく作る / no section yet: start one at the end
        body = "\n".join(lines).rstrip("\n")
        block = "\n".join(["accounts:", "  profiles:", *items(4)])
        new_text = (body + "\n\n" if body.strip() else "") + block + "\n"
    else:
        # accounts 節の終わり = 次の最上位キー / the section ends at the next top-level key
        end = next(
            (i for i in range(top + 1, len(lines)) if _is_content(lines[i]) and _indent_of(lines[i]) == 0),
            len(lines),
        )
        profiles_header = re.compile(r"^\s+profiles\s*:\s*(#.*)?$")
        header = next((i for i in range(top + 1, end) if profiles_header.match(lines[i])), None)
        if header is None:
            if any(re.match(r"^\s+profiles\s*:", lines[i]) for i in range(top + 1, end)):
                raise ConfigEditError("accounts.profiles is written inline; edit it by hand")
            # profiles が無い: accounts の直下に作る / no profiles yet: start it
            insert_at, new_lines = top + 1, ["  profiles:", *items(4)]
        else:
            header_indent = _indent_of(lines[header])
            block_end = next(
                (
                    i
                    for i in range(header + 1, end)
                    if _is_content(lines[i]) and _indent_of(lines[i]) <= header_indent
                ),
                end,
            )
            content = [i for i in range(header + 1, block_end) if _is_content(lines[i])]
            first_item = next((i for i in content if lines[i].lstrip().startswith("- ")), None)
            # 既存の項目と同じ字下げで、最後の項目の後ろに足す。
            # Same indentation as the existing items, after the last of them.
            item_indent = _indent_of(lines[first_item]) if first_item is not None else header_indent + 2
            insert_at = (content[-1] if content else header) + 1
            new_lines = items(item_indent)
        lines[insert_at:insert_at] = new_lines
        new_text = "\n".join(lines) + "\n"

    # 書き出す前に読み直して確かめる: 既存のプロファイルがそのまま残り、
    # 追加分が末尾に並んでいること。
    # Parse it back before anyone writes it: the existing profiles are intact
    # and the new ones follow them.
    def names(source: str) -> list[tuple[str, str]]:
        loaded = yaml.safe_load(source) or {}
        accounts = AccountsConfig.model_validate(
            (loaded.get("accounts") if isinstance(loaded, dict) else None) or {}
        )
        return [(profile.name, profile.config_dir) for profile in accounts.profiles]

    try:
        before, after = names(text), names(new_text)
    except Exception as exc:  # YAMLとpydanticの両方の失敗を拾う
        raise ConfigEditError(f"the edited config does not parse: {exc}") from exc
    if after != before + entries:
        raise ConfigEditError("the accounts section has a shape this command cannot edit safely")
    return new_text


def _profiles_in(text: str) -> list[dict[str, Any]]:
    """The profiles in a config text, as plain dicts with defaults filled in.

    設定テキスト中のプロファイルを、既定値を補った辞書のリストで返す。
    """
    loaded = yaml.safe_load(text) or {}
    accounts = AccountsConfig.model_validate(
        (loaded.get("accounts") if isinstance(loaded, dict) else None) or {}
    )
    return [profile.model_dump() for profile in accounts.profiles]


def set_frozen_in_config_text(text: str, name: str, frozen: bool) -> str:
    """Return ``text`` with the profile ``name`` frozen or unfrozen.

    Freezing adds ``frozen: true`` right under the profile's first line;
    unfreezing removes the ``frozen:`` line, so the profile reads as it did
    before. As with :func:`add_profiles_to_config_text` the file is edited as
    text to keep its comments, and the result is parsed back: only that one
    profile's ``frozen`` may have changed, or :class:`ConfigEditError` is raised.

    ``text`` のプロファイル ``name`` を凍結(または解除)したものを返す。
    凍結ではプロファイルの1行目の直下に ``frozen: true`` を足し、解除では
    ``frozen:`` の行を消す(凍結前と同じ書き方に戻る)。
    :func:`add_profiles_to_config_text` と同じく、コメントを残すためテキストとして
    編集し、結果を読み直して検証する。そのプロファイルの ``frozen`` 以外が
    変わっていれば :class:`ConfigEditError` を送出する。
    """
    lines = text.splitlines()
    block_header = re.compile(r"^accounts\s*:\s*(#.*)?$")
    top = next((i for i, line in enumerate(lines) if block_header.match(line)), None)
    if top is None:
        raise ConfigEditError("no accounts section to edit")
    end = next(
        (i for i in range(top + 1, len(lines)) if _is_content(lines[i]) and _indent_of(lines[i]) == 0),
        len(lines),
    )
    profiles_header = re.compile(r"^\s+profiles\s*:\s*(#.*)?$")
    header = next((i for i in range(top + 1, end) if profiles_header.match(lines[i])), None)
    if header is None:
        raise ConfigEditError("accounts.profiles is missing or written inline; edit it by hand")
    header_indent = _indent_of(lines[header])
    block_end = next(
        (i for i in range(header + 1, end) if _is_content(lines[i]) and _indent_of(lines[i]) <= header_indent),
        end,
    )
    content = [i for i in range(header + 1, block_end) if _is_content(lines[i])]
    starts = [i for i in content if lines[i].lstrip().startswith("- ")]
    if not starts:
        raise ConfigEditError("accounts.profiles has no entries")
    item_indent = _indent_of(lines[starts[0]])
    starts = [i for i in starts if _indent_of(lines[i]) == item_indent]

    # 対象のプロファイルの行範囲を探す。name は1行目(``- name: x``)でも、
    # 2行目以降(``  name: x``)でもよい。
    # Find the target profile's lines; ``name`` may be on the dash line or a later one.
    key_pad = item_indent + 2
    name_line = re.compile(r"^(\s*-\s+|\s+)name\s*:\s*(.*?)\s*(#.*)?$")
    target: tuple[int, int] | None = None
    for position, start in enumerate(starts):
        stop = starts[position + 1] if position + 1 < len(starts) else block_end
        for i in range(start, stop):
            match = name_line.match(lines[i])
            if not match or (i != start and _indent_of(lines[i]) != key_pad):
                continue
            try:
                value = yaml.safe_load(match.group(2))
            except yaml.YAMLError:
                continue
            if value == name:
                target = (start, stop)
                break
        if target is not None:
            break
    if target is None:
        raise ConfigEditError(f"profile {name!r} was not found in a form this command can edit")

    start, stop = target
    frozen_line = re.compile(r"^\s+frozen\s*:")
    existing = [i for i in range(start + 1, stop) if frozen_line.match(lines[i]) and _indent_of(lines[i]) == key_pad]
    if lines[start].lstrip()[2:].lstrip().startswith("frozen"):
        # ``- frozen: ...`` と1行目に書いてある形には手を出さない。
        # ``- frozen: ...`` on the dash line itself: not something to guess at.
        raise ConfigEditError(f"profile {name!r} has frozen on its first line; edit it by hand")
    for i in reversed(existing):
        del lines[i]
    if frozen:
        lines.insert(start + 1, " " * key_pad + "frozen: true")
    new_text = "\n".join(lines) + "\n"

    # 読み直して、対象の frozen だけが変わったことを確かめる。
    # Parse it back: only the target's frozen may differ.
    try:
        before, after = _profiles_in(text), _profiles_in(new_text)
    except Exception as exc:  # YAMLとpydanticの両方の失敗を拾う
        raise ConfigEditError(f"the edited config does not parse: {exc}") from exc
    expected = [{**profile, "frozen": frozen} if profile["name"] == name else profile for profile in before]
    if after != expected:
        raise ConfigEditError("the accounts section has a shape this command cannot edit safely")
    return new_text


def write_config_with_backup(path: Path, text: str) -> Path | None:
    """Write ``text`` to the config file, keeping a copy of what was there.

    Returns the backup's path, or ``None`` when the file is new.

    設定ファイルへ ``text`` を書き込む。元の内容は控えを残す。
    控えのパスを返す(新規作成の場合は ``None``)。
    """
    backup: Path | None = None
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = path.with_name(f"{path.name}.spillway-bak-{time.strftime('%Y%m%d%H%M%S')}")
        backup.write_bytes(path.read_bytes())
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    if backup is not None:
        # 元のファイルの権限を引き継ぐ / carry the original's permissions over
        os.chmod(temporary, path.stat().st_mode & 0o777)
    os.replace(temporary, path)
    return backup


# ----------------------------------------------------------------------
# 選択 / choosing
# ----------------------------------------------------------------------


class UnknownAccountError(ValueError):
    """An account was named that the config does not define.

    設定に定義されていないアカウント名が指定された。
    """


class FrozenAccountError(UnknownAccountError):
    """An account was named explicitly, but it is frozen.

    A subclass of :class:`UnknownAccountError` so every place that refuses an
    unknown name refuses this one the same way.

    アカウントが明示的に指定されたが、凍結中である。
    :class:`UnknownAccountError` の派生にしてあり、未知の名前を断る箇所では
    どこでも同じように断られる。
    """


def _by_name(accounts: AccountsConfig, name: str) -> AccountProfile:
    for profile in accounts.profiles:
        if profile.name == name:
            return profile
    known = ", ".join(profile.name for profile in accounts.profiles) or "-"
    raise UnknownAccountError(f"unknown account {name!r} (configured: {known})")


def choose_account(
    accounts: AccountsConfig,
    directory: Path,
    env: Mapping[str, str],
    status: Mapping[str, Any] | None,
    pins: Mapping[str, Mapping[str, Any]],
    now: float | None = None,
    recent: Mapping[str, Mapping[str, Any]] | None = None,
) -> Choice:
    """Decide which account a session starting in ``directory`` should use.

    In order: the :data:`ACCOUNT_ENV_VAR` environment variable, an explicit
    ``CLAUDE_CONFIG_DIR`` (respected as is), a pin on the directory, a
    ``projects`` entry in the config, and only then quota - the account whose
    tightest window (see :func:`effective_remaining`) has the most left, an
    earlier profile winning while it is within
    ``prefer_margin_pct`` of the best. ``status`` is the proxy's status
    payload, or ``None`` when it could not be read. ``recent`` holds the
    earlier quota-based choices per directory: one still within
    ``sticky_minutes`` is kept, unless that account has run low since.

    ``directory`` で始まるセッションが使うべきアカウントを決める。
    順に、環境変数 :data:`ACCOUNT_ENV_VAR`、明示された ``CLAUDE_CONFIG_DIR``
    (そのまま尊重する)、ディレクトリへの固定、設定の ``projects``、そして最後に
    quota(残量が最も多いアカウント。ただし最良との差が ``prefer_margin_pct``
    以内なら先に書いたプロファイル)。``status`` はプロキシのステータスで、
    読めなかった場合は ``None``。``recent`` はディレクトリごとの、残量による
    以前の選択。``sticky_minutes`` 以内のものは、そのアカウントの残量がその後
    少なくなっていない限り、そのまま使い続ける。
    """
    if not accounts.profiles:
        return Choice(None, "not_configured")

    named = env.get(ACCOUNT_ENV_VAR)
    if named:
        profile = _by_name(accounts, named)
        if profile.frozen:
            # 明示的に名指しされた凍結中のアカウントは、黙って別のものに替えず断る。
            # Named outright but frozen: refuse, rather than quietly use another.
            raise FrozenAccountError(
                f"account {named!r} is frozen (run `claude-spillway account unfreeze {named}`)"
            )
        return Choice(profile, "env")
    if env.get(CONFIG_DIR_ENV_VAR):
        # 利用者が自分で設定ディレクトリを指定している。上書きしない。
        # The person set the config directory themselves; leave it alone.
        return Choice(None, "config_dir_set")

    # ここから先の候補は凍結されていないプロファイルだけ。
    # From here on only the profiles that are not frozen are candidates.
    active = accounts.active_profiles()
    if not active:
        # すべて凍結中: 何も変えない(アカウント未設定と同じ扱い)。
        # Everything is frozen: change nothing, as if none were configured.
        return Choice(None, "all_frozen")
    passed_over: str | None = None

    pinned = find_pin(directory, pins)
    if pinned is not None:
        profile = _by_name(accounts, pinned[1]["account"])
        if not profile.frozen:
            return Choice(profile, "pin")
        # 凍結中のアカウントへの固定は残したまま、今回は使わずに次の規則へ進む。
        # A pin to a frozen account is kept, but passed over for now.
        passed_over = profile.name

    project = find_project_profile(directory, accounts)
    if project is not None:
        return Choice(project, "project", passed_over=passed_over)
    if passed_over is None:
        # 凍結中のプロファイルの projects に該当していたかを、記録のために調べる。
        # Note whether a frozen profile's projects matched, for the record.
        matched = _match_projects(directory, accounts.profiles)
        if matched is not None and matched.frozen:
            passed_over = matched.name

    first = active[0]
    if accounts.selection != "most_remaining" or len(active) == 1:
        return Choice(first, "first", passed_over=passed_over)
    if status is None:
        # 残量が分からないので、優先順位の高いものにしておく。
        # No quota to go by: take the preferred one.
        return Choice(first, "proxy_unreachable", passed_over=passed_over)

    tracked = [item for item in status.get("accounts") or [] if isinstance(item, dict)]
    remaining: dict[str, float | None] = {}
    for profile in active:
        account = match_tracked_account(profile, tracked)
        remaining[profile.name] = (
            effective_remaining(
                account.get("anthropic") or {}, now, include_fable=accounts.consider_fable
            )
            if account
            else None
        )
    margin = accounts.prefer_margin_pct / 100.0
    # このディレクトリに対する直近の選択が期限内なら、それを使い続ける。
    # エディタ拡張機能は1ウィンドウで複数のプロセスを起動するため、そのたびに
    # 選び直すと、会話と補助プロセスが別のアカウントになりうる。ただし、その
    # アカウントの残量が少なくなっていれば、期限前でも選び直す。
    # Keep a recent choice for this directory while it is fresh. An editor
    # extension starts several processes per window, and choosing anew for each
    # could split a conversation and its helpers across accounts. It is dropped
    # early once that account has run low.
    moment = time.time() if now is None else now
    entry = (recent or {}).get(str(directory.resolve()))
    if entry is not None and moment - entry["at"] < accounts.sticky_minutes * 60:
        # 凍結したアカウントは active に無いので、ここで自然に選び直しになる。
        # A frozen account is not in ``active``, so it is simply chosen afresh.
        kept = next((p for p in active if p.name == entry["account"]), None)
        if kept is not None:
            left = remaining[kept.name]
            if left is None or left >= margin:
                return Choice(kept, "sticky", remaining, passed_over=passed_over)
    # プロキシがまだ見ていないアカウントは満タンとして扱う。低く見積もると
    # 一度も選ばれず、いつまでも観測できないままになるため。
    # An account the proxy has not seen yet counts as full: assumed low, it
    # would never be chosen, and so never be seen.
    known = {name: 1.0 if value is None else value for name, value in remaining.items()}
    best = max(known.values())
    for profile in active:
        if known[profile.name] >= best - margin:
            return Choice(profile, "most_remaining", remaining, passed_over=passed_over)
    return Choice(first, "most_remaining", remaining, passed_over=passed_over)  # 到達しない / unreachable


class AccountsConfigWatcher:
    """Keep the proxy's view of the ``accounts`` section current while it runs.

    The proxy reads its config once at startup, but freezing an account should
    take effect without a restart. This re-reads the config file whenever its
    modification time changes - only the ``accounts`` section is taken from
    it; everything else stays as it was at startup. A file that fails to parse
    is logged and the previous accounts are kept.

    It also answers whether an account the proxy tracks belongs to a frozen
    profile. The identities of frozen profiles come from files inside their
    config directories, so they are cached and re-read only after the config
    changes or ``identity_ttl`` seconds.

    稼働中のプロキシが持つ ``accounts`` 節を最新に保つ。
    プロキシは設定を起動時に1回だけ読むが、アカウントの凍結は再起動なしで効いて
    ほしい。そのため設定ファイルの更新時刻が変わるたびに読み直す。使うのは
    ``accounts`` 節だけで、他の節は起動時のままにする。読めない内容になっていれば
    ログに残し、それまでの内容を使い続ける。
    また、プロキシが追跡中のアカウントが凍結中のプロファイルのものかを判定する。
    凍結中のプロファイルの識別子は設定ディレクトリ内のファイルから読むため、
    設定が変わるか ``identity_ttl`` 秒が経つまではキャッシュを使う。
    """

    def __init__(
        self,
        config_path: Path | None,
        accounts: AccountsConfig,
        *,
        identity_ttl: float = 60.0,
    ) -> None:
        self._path = config_path
        self._accounts = accounts
        self._mtime = self._stat()
        self._identity_ttl = identity_ttl
        #: 読み直すたびに増える番号。呼び出し側のキャッシュの鍵に使える。
        #: Bumped on every reload; callers can key their caches on it.
        self.version = 0
        self._frozen_cache: tuple[int, float, list[tuple[str | None, str | None]]] | None = None

    def _stat(self) -> int | None:
        if self._path is None:
            return None
        try:
            return self._path.stat().st_mtime_ns
        except OSError:
            return None

    @property
    def accounts(self) -> AccountsConfig:
        """The current ``accounts`` section, re-read if the file has changed.

        現在の ``accounts`` 節。ファイルが変わっていれば読み直す。
        """
        mtime = self._stat()
        if mtime is not None and mtime != self._mtime:
            # 読めても読めなくても、同じ更新時刻では二度読まない(ログを繰り返さないため)。
            # Whether or not it parses, the same mtime is not tried twice.
            self._mtime = mtime
            try:
                self._accounts = Settings.load(self._path).accounts
            except Exception as exc:  # noqa: BLE001
                _logger.warning("could not re-read accounts from %s: %s", self._path, exc)
            else:
                self.version += 1
                _logger.info(
                    "accounts re-read from %s (frozen: %s)",
                    self._path,
                    ", ".join(p.name for p in self._accounts.profiles if p.frozen) or "none",
                )
        return self._accounts

    def _frozen_identities(self) -> list[tuple[str | None, str | None]]:
        accounts = self.accounts
        now = time.time()
        cached = self._frozen_cache
        if cached is not None and cached[0] == self.version and now - cached[1] < self._identity_ttl:
            return cached[2]
        identities = [profile_identity(profile) for profile in accounts.profiles if profile.frozen]
        self._frozen_cache = (self.version, now, identities)
        return identities

    def is_frozen(self, organization_id: str | None, account_uuid: str | None) -> bool:
        """Whether a tracked account with these identifiers belongs to a frozen profile.

        An account matching no profile at all is not frozen; nor is a frozen
        profile whose identity cannot be read (signed out, keychain-only).

        この識別子を持つ追跡中のアカウントが、凍結中のプロファイルのものか。
        どのプロファイルにも一致しないアカウントは凍結扱いにしない。識別子を
        読めない凍結中のプロファイル(サインアウト済み・キーチェーンのみ)も同様。
        """
        tracked = {"organization_id": organization_id, "account_uuid": account_uuid}
        return any(
            identity_matches(uuid, organization, tracked)
            for uuid, organization in self._frozen_identities()
        )


def fetch_status(settings: Settings, timeout: float = _STATUS_TIMEOUT_SECONDS) -> dict[str, Any] | None:
    """Read the running proxy's status, or ``None`` if it cannot be reached.

    稼働中のプロキシのステータスを読む。到達できなければ ``None``。
    """
    host = settings.listen.host
    if host in ("0.0.0.0", "::", ""):
        # 全インターフェースで待ち受けている場合は、ループバックへ問い合わせる。
        # Listening on every interface: ask over loopback.
        host = "127.0.0.1"
    url = f"http://{host}:{settings.listen.port}/_spillway/status"
    try:
        # 環境のHTTPプロキシ設定を経由させない(相手は同じ機のプロキシ自身)。
        # Bypass any HTTP proxy from the environment: the peer is this machine.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=timeout) as response:
            data = json.loads(response.read())
    except (OSError, ValueError, urllib.error.URLError):
        return None
    return data if isinstance(data, dict) else None


# ----------------------------------------------------------------------
# 起動ラッパー / the launcher
# ----------------------------------------------------------------------

_USAGE = """\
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
would otherwise override the profile's sign-in. See `claude-spillway account list` for the current choice.

options:
  -h, --help  show this help message and exit

claude-spillwayの設定の `accounts` から選んだClaudeアカウントでClaude Codeを
起動します。CLAUDE_CONFIG_DIR を設定したうえで、COMMAND と ARGS をそのまま実行します。
選ぶ順は、1. 環境変数 CLAUDE_SPILLWAY_ACCOUNT、2. `claude-spillway account pin`
による固定、3. 設定の `projects`、4. 残量の最も多いアカウント、です。
"""


def _log_decision(message: str) -> None:
    """Append one line about a launch to the log file. Never raises.

    起動についての1行をログファイルへ追記する。失敗しても例外にしない。
    """
    try:
        directory = user_data_dir()
        directory.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        with (directory / LAUNCH_LOG_FILE_NAME).open("a", encoding="utf-8") as log:
            log.write(f"{stamp} {message}\n")
    except OSError:
        pass


def prepare_environment(
    settings: Settings, directory: Path, env: Mapping[str, str]
) -> tuple[dict[str, str], Choice]:
    """Return the environment to launch with, and the choice behind it.

    A one-shot pin is used up here.

    起動に使う環境変数と、その元になった選択を返す。1回限りの固定はここで消費する。
    """
    accounts = settings.accounts
    pins = load_pins()
    pinned = find_pin(directory, pins)
    frozen_names = {profile.name for profile in accounts.profiles if profile.frozen}
    needs_status = (
        len(accounts.active_profiles()) > 1
        and accounts.selection == "most_remaining"
        and not env.get(ACCOUNT_ENV_VAR)
        and not env.get(CONFIG_DIR_ENV_VAR)
        # 凍結中のアカウントへの固定は効かないので、残量で選ぶことになる。
        # A pin to a frozen account does not apply, so quota decides.
        and (pinned is None or pinned[1]["account"] in frozen_names)
        and find_project_profile(directory, accounts) is None
    )
    # ステータスの問い合わせは、残量で選ぶ場合に限る(起動を遅らせないため)。
    # The status is only asked for when quota decides, to keep the start quick.
    status = fetch_status(settings) if needs_status else None
    choice = choose_account(accounts, directory, env, status, pins, recent=load_recent())
    informed = choice.remaining is not None and any(
        value is not None for value in choice.remaining.values()
    )
    # プロキシが何も観測していない状態(再起動直後など)での選択は、根拠が無いので
    # 記録しない。記録すると、当て推量の結果を数時間引きずってしまう。
    # A choice made while the proxy has no reading at all (right after a
    # restart, say) is a guess, and is not recorded: it would otherwise stick
    # for hours.
    if (
        choice.reason == "most_remaining"
        and choice.profile is not None
        and accounts.sticky_minutes > 0
        and informed
    ):
        # 残量で選び直したときだけ記録する。使い続けている間は時刻を更新しないので、
        # 開きっぱなしのウィンドウでも、期限が来れば選び直される。
        # Recorded only on a fresh quota-based choice. The time is not renewed
        # while the choice is being kept, so even a window that stays open gets
        # a fresh choice once the period is up.
        try:
            remember_choice(directory, choice.profile.name, accounts.sticky_minutes * 60)
        except OSError:
            pass

    launch_env = dict(env)
    if choice.profile is not None:
        launch_env[CONFIG_DIR_ENV_VAR] = str(expand_dir(choice.profile.config_dir))
        if has_stored_sign_in(choice.profile):
            # 環境変数の認証情報はプロファイルのサインインより優先される。残したままだと、
            # どのプロファイルを選んでも同じアカウントで動き、選んだ意味が無くなる。
            # プロファイルが自前のサインインを持っている場合に限って外す(持たない
            # プロファイルは、環境変数の認証情報で動かす想定とみなして残す)。
            # A credential in the environment outranks the profile's sign-in:
            # left in place, every profile would run as the same account and
            # the choice would mean nothing. It is dropped only when the
            # profile has a sign-in of its own; one without is taken to rely on
            # the environment, and keeps it.
            dropped = tuple(name for name in CREDENTIAL_ENV_VARS if launch_env.pop(name, None))
            if dropped:
                choice = replace(choice, dropped_env=dropped)
    if choice.reason == "pin":
        pinned = find_pin(directory, pins)
        if pinned is not None and pinned[1].get("once"):
            clear_pin(Path(pinned[0]))
    return launch_env, choice


def _run_command(command: list[str], env: dict[str, str]) -> None:
    """Hand over to ``command``: replace this process, or on Windows run it as a child.

    Raises :class:`OSError` when the command cannot be started.

    ``command`` に処理を引き渡す。このプロセスを置き換えるか、Windowsでは子として実行する。
    コマンドを起動できなければ :class:`OSError` を送出する。
    """
    if os.name == "nt":
        # Windowsのexecは親へ終了を正しく伝えないため、子として実行して終了コードを返す。
        # exec on Windows does not hand the exit status back properly; run as a child.
        sys.exit(subprocess.call(command, env=env))
    os.execvpe(command[0], command, env)


def launch_main(argv: list[str] | None = None) -> None:
    """Entry point of ``claude-spillway-launch``.

    ``claude-spillway-launch`` のエントリーポイント。
    """
    command = list(sys.argv[1:] if argv is None else argv)
    if not command or command[0] in ("-h", "--help"):
        print(_USAGE, end="")
        sys.exit(0 if command else 2)

    directory = Path.cwd()
    try:
        settings = Settings.load(resolve_config_path(None))
        launch_env, choice = prepare_environment(settings, directory, os.environ)
    except UnknownAccountError as exc:
        print(f"claude-spillway-launch: {exc}", file=sys.stderr)
        sys.exit(2)
    except Exception as exc:  # noqa: BLE001
        # 選択に失敗しても、Claude Codeの起動は妨げない。何も変えずに起動する。
        # A failure to choose must never keep Claude Code from starting: launch
        # it untouched.
        _log_decision(f"cwd={directory} error={exc!r}; launching unchanged")
        launch_env, choice = dict(os.environ), Choice(None, "error")

    name = choice.profile.name if choice.profile is not None else "-"
    detail = ""
    if choice.remaining is not None:
        detail = " remaining=" + ",".join(
            f"{key}:{'?' if value is None else f'{value * 100:.0f}%'}"
            for key, value in choice.remaining.items()
        )
    if choice.dropped_env:
        detail += " dropped_env=" + ",".join(choice.dropped_env)
    if choice.passed_over:
        detail += f" passed_over_frozen={choice.passed_over}"
    _log_decision(f"cwd={directory} account={name} reason={choice.reason}{detail}")

    try:
        _run_command(command, launch_env)
    except OSError as exc:
        print(f"claude-spillway-launch: cannot run {command[0]!r}: {exc}", file=sys.stderr)
        sys.exit(127)
