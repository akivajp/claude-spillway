"""Tests for choosing the Claude account a new session starts under.

新しいセッションを始めるClaudeアカウントの選択のテスト。
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from claude_spillway import i18n, profiles
from claude_spillway.backends import ProxyBackends
from claude_spillway.config import AccountProfile, AccountsConfig, Settings
from claude_spillway.profiles import (
    ACCOUNT_ENV_VAR,
    CONFIG_DIR_ENV_VAR,
    UnknownAccountError,
    choose_account,
    effective_remaining,
    match_tracked_account,
    profile_identity,
)
from claude_spillway.proxy_app import create_app

_NOW = 1_800_000_000.0


def _accounts(tmp_path: Path, **overrides: object) -> AccountsConfig:
    """Two profiles, ``personal`` first, with the organization given in config.

    2つのプロファイル(``personal`` が先頭)。組織は設定で与える。
    """
    return AccountsConfig(
        profiles=[
            AccountProfile(name="personal", config_dir=str(tmp_path / "personal"), organization_id="org-p"),
            AccountProfile(
                name="team",
                config_dir=str(tmp_path / "team"),
                organization_id="org-t",
                projects=[str(tmp_path / "work" / "*")],
            ),
        ],
        **overrides,
    )


def _status(personal_used: float | None, team_used: float | None) -> dict:
    """A status payload with the given 5-hour utilization per account.

    アカウントごとの5時間窓の使用率を指定したステータス。None なら未観測。
    """
    accounts = []
    for org, used in (("org-p", personal_used), ("org-t", team_used)):
        if used is not None:
            accounts.append(
                {
                    "id": f"org:{org}",
                    "organization_id": org,
                    "account_uuid": None,
                    "anthropic": {"utilization_5h": used, "reset_5h": _NOW + 3600},
                }
            )
    return {"accounts": accounts}


# ----------------------------------------------------------------------
# プロファイルの識別 / identifying a profile
# ----------------------------------------------------------------------


def test_identity_is_read_from_the_profile(tmp_path: Path) -> None:
    """設定に無ければ、プロファイル内のファイルから組織を読むこと。

    ``.claude.json`` を優先し、無ければ ``.credentials.json`` の組織キーだけを読む。
    """
    with_account = tmp_path / "a"
    with_account.mkdir()
    (with_account / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"accountUuid": "uuid-a", "organizationUuid": "org-a"}})
    )
    only_credentials = tmp_path / "b"
    only_credentials.mkdir()
    (only_credentials / ".claude.json").write_text(json.dumps({"userID": "x"}))
    (only_credentials / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "secret"}, "organizationUuid": "org-b"})
    )

    assert profile_identity(AccountProfile(name="a", config_dir=str(with_account))) == (
        "uuid-a",
        "org-a",
    )
    assert profile_identity(AccountProfile(name="b", config_dir=str(only_credentials))) == (
        None,
        "org-b",
    )
    # 設定の値が優先され、ディレクトリが無くても落ちない。
    # Config values win, and a missing directory is not an error.
    missing = AccountProfile(name="c", config_dir=str(tmp_path / "nope"), organization_id="org-c")
    assert profile_identity(missing) == (None, "org-c")


def test_tracked_account_is_matched_by_organization(tmp_path: Path) -> None:
    accounts = _accounts(tmp_path)
    tracked = _status(0.1, 0.2)["accounts"]
    matched = match_tracked_account(accounts.profiles[1], tracked)
    assert matched is not None and matched["organization_id"] == "org-t"
    assert match_tracked_account(accounts.profiles[1], tracked[:1]) is None


# ----------------------------------------------------------------------
# 残量 / remaining quota
# ----------------------------------------------------------------------


def test_remaining_is_the_tightest_window() -> None:
    reading = {
        "utilization_5h": 0.2,
        "reset_5h": _NOW + 60,
        "utilization_7d": 0.7,
        "reset_7d": _NOW + 60,
    }
    assert effective_remaining(reading, _NOW) == pytest.approx(0.3)


def test_a_window_past_its_reset_counts_as_full() -> None:
    """リセット時刻を過ぎた窓は、古い数値に関わらず満タンとして数えること。

    しばらく使っていないアカウントの観測値は更新が止まっているため。
    """
    stale = {
        "utilization_5h": 0.95,
        "reset_5h": _NOW - 60,
        "utilization_7d": 0.4,
        "reset_7d": _NOW + 60,
    }
    assert effective_remaining(stale, _NOW) == pytest.approx(0.6)
    assert effective_remaining({}, _NOW) is None


# ----------------------------------------------------------------------
# 選択 / choosing
# ----------------------------------------------------------------------


def test_nothing_is_chosen_without_profiles(tmp_path: Path) -> None:
    choice = choose_account(AccountsConfig(), tmp_path, {}, None, {})
    assert choice.profile is None and choice.reason == "not_configured"


def test_the_account_with_more_left_is_chosen(tmp_path: Path) -> None:
    choice = choose_account(_accounts(tmp_path), tmp_path, {}, _status(0.9, 0.2), {}, _NOW)
    assert choice.profile is not None and choice.profile.name == "team"
    assert choice.reason == "most_remaining"
    assert choice.remaining == {"personal": pytest.approx(0.1), "team": pytest.approx(0.8)}


def test_the_first_profile_wins_within_the_margin(tmp_path: Path) -> None:
    """差が小さいうちは先頭のプロファイルを選ぶこと(並び順が優先順位)。

    personal 65% / team 70% は差5ポイントで、既定のマージン10以内。
    """
    choice = choose_account(_accounts(tmp_path), tmp_path, {}, _status(0.35, 0.3), {}, _NOW)
    assert choice.profile is not None and choice.profile.name == "personal"


def test_an_unseen_account_is_assumed_full(tmp_path: Path) -> None:
    """プロキシがまだ見ていないアカウントは満タンとして扱うこと。

    低く見積もると一度も選ばれず、観測もできないままになる。
    """
    choice = choose_account(_accounts(tmp_path), tmp_path, {}, _status(0.9, None), {}, _NOW)
    assert choice.profile is not None and choice.profile.name == "team"
    assert choice.remaining is not None and choice.remaining["team"] is None


def test_first_profile_when_the_proxy_cannot_be_reached(tmp_path: Path) -> None:
    choice = choose_account(_accounts(tmp_path), tmp_path, {}, None, {})
    assert choice.profile is not None and choice.profile.name == "personal"
    assert choice.reason == "proxy_unreachable"


def test_selection_first_ignores_quota(tmp_path: Path) -> None:
    accounts = _accounts(tmp_path, selection="first")
    choice = choose_account(accounts, tmp_path, {}, _status(0.99, 0.0), {}, _NOW)
    assert choice.profile is not None and choice.profile.name == "personal"
    assert choice.reason == "first"


def test_a_project_entry_outranks_quota(tmp_path: Path) -> None:
    """設定の projects に該当するディレクトリは、残量に関わらずそのアカウントになること。

    一致は配下のディレクトリにも及ぶ。
    """
    inside = tmp_path / "work" / "acme" / "src"
    inside.mkdir(parents=True)
    choice = choose_account(_accounts(tmp_path), inside, {}, _status(0.0, 0.99), {}, _NOW)
    assert choice.profile is not None and choice.profile.name == "team"
    assert choice.reason == "project"


def test_a_pin_outranks_a_project_entry(tmp_path: Path) -> None:
    inside = tmp_path / "work" / "acme"
    inside.mkdir(parents=True)
    pins = {str(inside.resolve()): {"account": "personal", "once": False}}
    choice = choose_account(_accounts(tmp_path), inside / "sub", {}, _status(0.5, 0.5), pins, _NOW)
    assert choice.profile is not None and choice.profile.name == "personal"
    assert choice.reason == "pin"


def test_the_environment_variable_outranks_everything(tmp_path: Path) -> None:
    inside = tmp_path / "work" / "acme"
    inside.mkdir(parents=True)
    pins = {str(inside.resolve()): {"account": "team", "once": False}}
    env = {ACCOUNT_ENV_VAR: "personal", CONFIG_DIR_ENV_VAR: "/somewhere/else"}
    choice = choose_account(_accounts(tmp_path), inside, env, _status(0.9, 0.0), pins, _NOW)
    assert choice.profile is not None and choice.profile.name == "personal"
    assert choice.reason == "env"


def test_an_existing_config_dir_is_respected(tmp_path: Path) -> None:
    """利用者が CLAUDE_CONFIG_DIR を指定している場合は上書きしないこと。

    A config directory the person set themselves is left alone.
    """
    env = {CONFIG_DIR_ENV_VAR: "/somewhere/else"}
    choice = choose_account(_accounts(tmp_path), tmp_path, env, _status(0.9, 0.0), {}, _NOW)
    assert choice.profile is None and choice.reason == "config_dir_set"


def test_an_unknown_account_name_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(UnknownAccountError):
        choose_account(_accounts(tmp_path), tmp_path, {ACCOUNT_ENV_VAR: "nope"}, None, {})


# ----------------------------------------------------------------------
# 固定と起動 / pins and launching
# ----------------------------------------------------------------------


def test_pins_are_saved_and_removed(tmp_path: Path) -> None:
    profiles.set_pin(tmp_path, "team")
    assert profiles.find_pin(tmp_path / "deep" / "er", profiles.load_pins()) is not None
    assert profiles.clear_pin(tmp_path) is True
    assert profiles.clear_pin(tmp_path) is False
    assert profiles.load_pins() == {}


def test_a_one_shot_pin_is_used_up_by_one_launch(tmp_path: Path) -> None:
    """``--once`` の固定は、1回の起動で消費されること。

    2回目の起動は、固定の無い通常の選び方に戻る。
    """
    settings = Settings.load(None)
    settings.accounts = _accounts(tmp_path, selection="first")
    profiles.set_pin(tmp_path, "team", once=True)

    env, choice = profiles.prepare_environment(settings, tmp_path, {})
    assert choice.reason == "pin"
    assert env[CONFIG_DIR_ENV_VAR] == str(tmp_path / "team")

    env, choice = profiles.prepare_environment(settings, tmp_path, {})
    assert choice.reason == "first"
    assert env[CONFIG_DIR_ENV_VAR] == str(tmp_path / "personal")


def test_launcher_runs_the_command_with_the_chosen_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ラッパーが、選んだ設定ディレクトリを付けてコマンドをそのまま実行すること。

    The command and its arguments are passed through untouched.
    """
    config = tmp_path / "config.yaml"
    config.write_text(
        "accounts:\n"
        "  selection: first\n"
        "  profiles:\n"
        f"    - {{name: personal, config_dir: {tmp_path / 'personal'}}}\n"
        f"    - {{name: team, config_dir: {tmp_path / 'team'}}}\n"
    )
    monkeypatch.setenv("CLAUDE_SPILLWAY_CONFIG", str(config))
    monkeypatch.setenv(ACCOUNT_ENV_VAR, "team")
    monkeypatch.delenv(CONFIG_DIR_ENV_VAR, raising=False)
    monkeypatch.chdir(tmp_path)
    ran: dict = {}

    # 引き渡しの関数ごと差し替える。execを使うかどうかはOSによって違うため
    # (Windowsでは子プロセスとして実行する)。
    # Replace the hand-over as a whole: whether it execs depends on the OS
    # (on Windows the command runs as a child process).
    def fake_run(command: list[str], env: dict[str, str]) -> None:
        ran.update(file=command[0], args=command, config_dir=env.get(CONFIG_DIR_ENV_VAR))

    monkeypatch.setattr(profiles, "_run_command", fake_run)
    profiles.launch_main(["/opt/claude", "--resume", "abc"])
    assert ran == {
        "file": "/opt/claude",
        "args": ["/opt/claude", "--resume", "abc"],
        "config_dir": str(tmp_path / "team"),
    }
    # 判断はログに1行残る / the decision is logged
    log = (profiles.user_data_dir() / profiles.LAUNCH_LOG_FILE_NAME).read_text(encoding="utf-8")
    assert "account=team reason=env" in log


@pytest.mark.parametrize(("language", "text"), [("en", "The account is chosen in this order"), ("ja", "アカウントは、次の順に選びます")])
def test_launcher_help_follows_the_display_language(
    language: str, text: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--help`` shows one language only. / ``--help`` は表示言語の文だけを出す。"""
    monkeypatch.setattr(i18n, "_language", language)
    with pytest.raises(SystemExit) as stopped:
        profiles.launch_main(["--help"])
    assert stopped.value.code == 0
    shown = capsys.readouterr().out
    assert text in shown
    assert ("起動します" in shown) == (language == "ja")


def test_launcher_changes_nothing_without_accounts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``accounts`` が未設定なら、環境を変えずにそのまま起動すること。

    Without an accounts section the launcher is a plain pass-through.
    """
    monkeypatch.delenv(CONFIG_DIR_ENV_VAR, raising=False)
    monkeypatch.delenv(ACCOUNT_ENV_VAR, raising=False)
    monkeypatch.chdir(tmp_path)
    ran: dict = {}
    monkeypatch.setattr(
        profiles,
        "_run_command",
        lambda command, env: ran.update(args=command, has=CONFIG_DIR_ENV_VAR in env),
    )
    profiles.launch_main(["claude"])
    assert ran == {"args": ["claude"], "has": False}


# ----------------------------------------------------------------------
# ステータスでの名前 / names in the status
# ----------------------------------------------------------------------


async def test_status_shows_the_configured_name(tmp_path: Path) -> None:
    """設定でアカウントに名前を付けていれば、ステータスの表示名がその名前になること。

    The configured profile name replaces the identifier's head as the label.
    """
    settings = Settings.load(None)
    settings.accounts = _accounts(tmp_path)

    def anthropic_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/oauth/usage":
            return httpx.Response(404, json={})
        return httpx.Response(
            200,
            headers={
                "anthropic-ratelimit-unified-5h-utilization": "0.3",
                "anthropic-organization-id": "org-t",
            },
            json={"id": "msg"},
        )

    backends = ProxyBackends(
        settings,
        anthropic_transport=httpx.MockTransport(anthropic_handler),
        ollama_transport=httpx.MockTransport(lambda request: httpx.Response(404)),
    )
    app = create_app(settings, backends=backends)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await client.post(
            "/v1/messages",
            json={"model": "claude-opus-4", "messages": []},
            headers={"authorization": "Bearer t"},
        )
        status = (await client.get("/_spillway/status")).json()
    await app.state.recovery_probe.stop()
    assert [(a["name"], a["label"]) for a in status["accounts"]] == [("team", "team")]
    await backends.aclose()


# ----------------------------------------------------------------------
# プロファイルの追加 / adding a profile
# ----------------------------------------------------------------------

_COMMENTED_CONFIG = """\
# 先頭のコメント / a leading comment
listen:
  port: 8787  # 行末のコメント / a trailing comment

# Ollamaの設定
ollama:
  api_key: ${OLLAMA_API_KEY}

log_level: INFO
"""


def _profile_names(text: str) -> list[tuple[str, str]]:
    import yaml

    loaded = yaml.safe_load(text)
    return [(item["name"], item["config_dir"]) for item in loaded["accounts"]["profiles"]]


def test_profiles_are_added_without_losing_comments() -> None:
    """設定ファイルのコメントと既存の内容を残したまま、accounts を追記すること。

    The section is appended as text, so every comment survives.
    """
    entries = [("default", "~/.claude"), ("team", "~/.claude-profiles/team")]
    edited = profiles.add_profiles_to_config_text(_COMMENTED_CONFIG, entries)
    assert edited.startswith(_COMMENTED_CONFIG.rstrip("\n"))
    assert "# 行末のコメント" in edited and "${OLLAMA_API_KEY}" in edited
    assert _profile_names(edited) == entries


def test_a_profile_is_appended_to_an_existing_list() -> None:
    """既にある profiles には、同じ字下げで末尾に足すこと。

    後ろに続く他のキーやコメントは動かさない。
    """
    config = (
        "accounts:\n"
        "    profiles:\n"
        "        - name: default\n"
        "          config_dir: ~/.claude\n"
        "          projects:\n"
        "            - ~/work/*\n"
        "        # 次のアカウントはここ / the next account goes here\n"
        "    selection: most_remaining\n"
        "log_level: INFO\n"
    )
    edited = profiles.add_profiles_to_config_text(config, [("team", "~/.claude-profiles/team")])
    assert _profile_names(edited) == [
        ("default", "~/.claude"),
        ("team", "~/.claude-profiles/team"),
    ]
    assert "        - name: team\n" in edited
    assert "# 次のアカウントはここ" in edited
    assert Settings.model_validate(__import__("yaml").safe_load(edited)).accounts.selection == (
        "most_remaining"
    )
    assert edited.endswith("log_level: INFO\n")


def test_profiles_are_started_under_an_accounts_section_without_one() -> None:
    config = "accounts:\n  selection: first\nlog_level: INFO\n"
    edited = profiles.add_profiles_to_config_text(config, [("team", "/srv/team")])
    assert _profile_names(edited) == [("team", "/srv/team")]


def test_a_new_config_file_gets_just_the_section() -> None:
    edited = profiles.add_profiles_to_config_text("", [("team", "/srv/team")])
    assert edited == "accounts:\n  profiles:\n    - name: team\n      config_dir: /srv/team\n"


def test_an_inline_section_is_refused_rather_than_guessed_at() -> None:
    """1行形式で書かれた節は、推測で書き換えずに断ること。

    An inline mapping is left for the person to edit.
    """
    with pytest.raises(profiles.ConfigEditError):
        profiles.add_profiles_to_config_text("accounts: {profiles: []}\n", [("team", "/srv/team")])


def test_values_needing_quotes_are_quoted() -> None:
    edited = profiles.add_profiles_to_config_text("", [("123", "/srv/my team: #1")])
    assert _profile_names(edited) == [("123", "/srv/my team: #1")]


def test_sharing_links_only_what_is_missing(tmp_path: Path) -> None:
    """共有は、メインにあって、プロファイルにまだ無いものだけをリンクすること。

    既にあるものは上書きせず、サインイン情報は共有しない。
    """
    main = tmp_path / "main"
    (main / "projects").mkdir(parents=True)
    (main / "settings.json").write_text("{}")
    (main / "CLAUDE.md").write_text("rules")
    (main / ".credentials.json").write_text("secret")
    profile = tmp_path / "team"
    profile.mkdir()
    (profile / "CLAUDE.md").write_text("own rules")

    linked, left_alone = profiles.share_with_main(profile, main)
    assert linked == ["projects", "settings.json"]
    assert left_alone == ["CLAUDE.md"]
    assert (profile / "projects").is_symlink() and (profile / "projects").resolve() == main / "projects"
    assert (profile / "CLAUDE.md").read_text() == "own rules"
    assert not (profile / ".credentials.json").exists()


def test_account_add_creates_registers_and_shares(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``account add`` が、プロファイル作成・共有・設定への登録を一度に行うこと。

    初回は、いま使っているアカウントも先頭に登録される。元の設定は控えが残る。
    """
    import sys

    from claude_spillway import cli

    home = tmp_path / "home"
    (home / ".claude" / "projects").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    # WindowsではホームディレクトリをUSERPROFILEから決める。
    # Windows takes the home directory from USERPROFILE.
    monkeypatch.setenv("USERPROFILE", str(home))
    config = tmp_path / "config.yaml"
    # 日本語を含むので、OSの既定の文字コードに頼らずUTF-8で書く(Windowsの既定はcp1252等)。
    # It holds Japanese, so write UTF-8 rather than the OS default (cp1252 and the like on Windows).
    config.write_text(_COMMENTED_CONFIG, encoding="utf-8")

    monkeypatch.setattr(
        sys, "argv", ["claude-spillway", "account", "add", "team", "-c", str(config), "--no-login"]
    )
    cli.main()

    profile_dir = home / ".claude-profiles" / "team"
    assert (profile_dir / "projects").is_symlink()
    assert _profile_names(config.read_text(encoding="utf-8")) == [
        ("default", "~/.claude"),
        ("team", "~/.claude-profiles/team"),
    ]
    assert "# 先頭のコメント" in config.read_text(encoding="utf-8")
    backups = list(tmp_path.glob("config.yaml.spillway-bak-*"))
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == _COMMENTED_CONFIG

    # 同じ名前の2回目は断り、設定を変えない / a second add of the same name is refused
    before = config.read_text(encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["claude-spillway", "account", "append", "team", "-c", str(config), "--no-login"]
    )
    with pytest.raises(SystemExit):
        cli.main()
    assert config.read_text(encoding="utf-8") == before


def test_environment_credentials_give_way_to_a_signed_in_profile(tmp_path: Path) -> None:
    """サインイン済みのプロファイルを選んだら、環境変数の認証情報を外して起動すること。

    環境変数の認証情報はプロファイルのサインインより優先されるため、残したままだと
    どのプロファイルを選んでも同じアカウントで動いてしまう。サインインを持たない
    プロファイルでは、環境変数に頼る想定とみなして残す。
    """
    settings = Settings.load(None)
    settings.accounts = _accounts(tmp_path, selection="first")
    (tmp_path / "team").mkdir()
    (tmp_path / "team" / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "team-secret", "refreshToken": "team-refresh"}})
    )
    # personal は環境変数のトークンで動かしているプロファイル。そこにも claudeAiOauth は
    # 書き込まれるが、更新用トークンの無い抜け殻であり、サインインとして使えない。
    # personal runs on the environment's token. It still has a claudeAiOauth
    # entry, but a husk without a refresh token that cannot sign in.
    (tmp_path / "personal").mkdir()
    (tmp_path / "personal" / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "", "scopes": ["user:inference"]}})
    )
    env = {"CLAUDE_CODE_OAUTH_TOKEN": "personal-long-lived", "PATH": "/bin"}

    # team はサインイン済み: 環境変数のトークンを外す / signed in: the token is dropped
    launch_env, choice = profiles.prepare_environment(settings, tmp_path, {**env, ACCOUNT_ENV_VAR: "team"})
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in launch_env
    assert choice.dropped_env == ("CLAUDE_CODE_OAUTH_TOKEN",)
    assert launch_env["PATH"] == "/bin"

    # personal は使えるサインインを持たない: 外すと認証できなくなるので、そのまま残す。
    # no usable sign-in of its own: dropping the token would leave it with none.
    launch_env, choice = profiles.prepare_environment(settings, tmp_path, env)
    assert launch_env["CLAUDE_CODE_OAUTH_TOKEN"] == "personal-long-lived"
    assert choice.dropped_env == ()


def test_a_recent_choice_is_kept_for_the_directory(tmp_path: Path) -> None:
    """残量で選んだアカウントは、同じディレクトリではしばらく使い続けること。

    エディタの1ウィンドウが起動する複数のプロセスを同じアカウントに揃えるため。
    期限が切れた場合と、そのアカウントの残量が少なくなった場合は選び直す。
    """
    accounts = _accounts(tmp_path)
    recent = {str(tmp_path.resolve()): {"account": "team", "at": _NOW - 600}}

    # 今は personal のほうが多いが、直近の選択(team)を継続する。
    # personal has more now, but the recent choice (team) is kept.
    kept = choose_account(accounts, tmp_path, {}, _status(0.1, 0.5), {}, _NOW, recent)
    assert kept.profile is not None and kept.profile.name == "team"
    assert kept.reason == "sticky"

    # 期限切れ(既定300分)なら選び直す / past the period: chosen afresh
    old = {str(tmp_path.resolve()): {"account": "team", "at": _NOW - 301 * 60}}
    fresh = choose_account(accounts, tmp_path, {}, _status(0.1, 0.5), {}, _NOW, old)
    assert fresh.profile is not None and fresh.profile.name == "personal"

    # 継続中のアカウントが残り5%まで減っていれば選び直す / run low: chosen afresh
    low = choose_account(accounts, tmp_path, {}, _status(0.1, 0.95), {}, _NOW, recent)
    assert low.profile is not None and low.profile.name == "personal"
    assert low.reason == "most_remaining"

    # 固定は継続中の選択より優先される / a pin still outranks it
    pins = {str(tmp_path.resolve()): {"account": "personal", "once": False}}
    pinned = choose_account(accounts, tmp_path, {}, _status(0.1, 0.5), pins, _NOW, recent)
    assert pinned.reason == "pin"


def test_launches_in_one_directory_land_on_one_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同じディレクトリでの連続した起動が、残量が逆転しても同じアカウントになること。

    Two launches in a row agree even though the quota flipped in between.
    """
    settings = Settings.load(None)
    settings.accounts = _accounts(tmp_path)
    readings = iter([_status(0.9, 0.2), _status(0.1, 0.6)])
    monkeypatch.setattr(profiles, "fetch_status", lambda _settings: next(readings))
    monkeypatch.setattr(
        profiles, "effective_remaining", lambda anthropic, now=None, **_: 1 - anthropic["utilization_5h"]
    )

    _, first = profiles.prepare_environment(settings, tmp_path, {})
    _, second = profiles.prepare_environment(settings, tmp_path, {})
    assert (first.profile.name, first.reason) == ("team", "most_remaining")
    assert (second.profile.name, second.reason) == ("team", "sticky")


def test_headroom_is_the_tightest_window_including_fable() -> None:
    """アカウントの余裕が、5時間窓・週次窓・Fable枠のうち最も逼迫したもので決まること。

    観測値の無い窓は計算から外し、リセット時刻を過ぎた窓は満タンとして数える。
    """
    reading = {
        "utilization_5h": 0.2,
        "reset_5h": _NOW + 60,
        "utilization_7d": 0.22,
        "reset_7d": _NOW + 60,
        "utilization_7d_fable": 0.42,
        "reset_7d_fable": _NOW + 60,
    }
    assert profiles.window_remaining(reading, _NOW) == {
        "5h": pytest.approx(0.8),
        "7d": pytest.approx(0.78),
        "fable": pytest.approx(0.58),
    }
    assert effective_remaining(reading, _NOW) == pytest.approx(0.58)
    assert effective_remaining(reading, _NOW, include_fable=False) == pytest.approx(0.78)
    # Fableの枠を観測していないアカウントは、残りの窓だけで決まる。
    # Without a Fable reading, the other windows decide.
    unseen = {k: v for k, v in reading.items() if "fable" not in k}
    assert effective_remaining(unseen, _NOW) == pytest.approx(0.78)
    # リセット済みのFableの枠は満タン / a Fable allowance past its reset is full
    assert effective_remaining({**reading, "reset_7d_fable": _NOW - 1}, _NOW) == pytest.approx(0.78)


def test_the_fable_allowance_can_decide_between_accounts(tmp_path: Path) -> None:
    """Fableの枠が逼迫しているアカウントより、余裕のあるアカウントを選ぶこと。

    5時間窓と週次窓は personal のほうが多いが、Fableの枠が残り5%しかない。
    consider_fable を切れば、Fableの枠を見ずに personal を選ぶ。
    """
    status = _status(0.1, 0.4)
    status["accounts"][0]["anthropic"].update(utilization_7d_fable=0.95, reset_7d_fable=_NOW + 3600)
    status["accounts"][1]["anthropic"].update(utilization_7d_fable=0.3, reset_7d_fable=_NOW + 3600)

    choice = choose_account(_accounts(tmp_path), tmp_path, {}, status, {}, _NOW)
    assert choice.profile is not None and choice.profile.name == "team"
    assert choice.remaining == {"personal": pytest.approx(0.05), "team": pytest.approx(0.6)}

    without = choose_account(_accounts(tmp_path, consider_fable=False), tmp_path, {}, status, {}, _NOW)
    assert without.profile is not None and without.profile.name == "personal"


# ----------------------------------------------------------------------
# 凍結 / frozen accounts
# ----------------------------------------------------------------------


def _with_team_frozen(tmp_path: Path, **overrides: object) -> AccountsConfig:
    """``team`` を凍結した2プロファイル構成。 / The two profiles, ``team`` frozen."""
    accounts = _accounts(tmp_path, **overrides)
    accounts.profiles[1].frozen = True
    return accounts


def test_a_frozen_account_is_never_chosen_by_quota(tmp_path: Path) -> None:
    """残量が多くても、凍結中のアカウントは選ばれないこと。

    A frozen account is skipped however much it has left.
    """
    choice = choose_account(
        _with_team_frozen(tmp_path), tmp_path, {}, _status(0.9, 0.0), {}, now=_NOW
    )
    assert choice.profile is not None and choice.profile.name == "personal"
    # 残る候補が1つなら、残量を見ずに先頭として選ぶ / one candidate left: no quota needed
    assert choice.reason == "first"


def test_a_pin_to_a_frozen_account_is_passed_over(tmp_path: Path) -> None:
    """凍結中のアカウントへの固定は無視され、何を無視したかが記録されること。

    The pin stays, but the choice falls through to the next rule.
    """
    pins = {str(tmp_path.resolve()): {"account": "team"}}
    choice = choose_account(_with_team_frozen(tmp_path), tmp_path, {}, None, pins, now=_NOW)
    assert choice.profile is not None and choice.profile.name == "personal"
    assert choice.passed_over == "team"


def test_projects_of_a_frozen_account_do_not_apply(tmp_path: Path) -> None:
    """凍結中のプロファイルの ``projects`` は効かないこと。

    A frozen profile's ``projects`` entry is passed over too.
    """
    work = tmp_path / "work" / "repo"
    work.mkdir(parents=True)
    choice = choose_account(_with_team_frozen(tmp_path), work, {}, None, {}, now=_NOW)
    assert choice.profile is not None and choice.profile.name == "personal"
    assert choice.passed_over == "team"


def test_naming_a_frozen_account_is_an_error(tmp_path: Path) -> None:
    """環境変数で凍結中のアカウントを名指ししたら、別のものに替えず断ること。

    Named outright, a frozen account is refused rather than replaced.
    """
    with pytest.raises(profiles.FrozenAccountError):
        choose_account(
            _with_team_frozen(tmp_path), tmp_path, {ACCOUNT_ENV_VAR: "team"}, None, {}, now=_NOW
        )


def test_a_recent_choice_of_a_frozen_account_is_dropped(tmp_path: Path) -> None:
    """直近に選んだアカウントが凍結されたら、期限内でも選び直すこと。

    A sticky choice does not outlive the account being frozen.
    """
    accounts = _accounts(tmp_path)
    accounts.profiles.append(
        AccountProfile(name="spare", config_dir=str(tmp_path / "spare"), organization_id="org-s")
    )
    accounts.profiles[1].frozen = True
    recent = {str(tmp_path.resolve()): {"account": "team", "at": _NOW - 60}}
    choice = choose_account(accounts, tmp_path, {}, _status(0.5, 0.0), {}, now=_NOW, recent=recent)
    assert choice.profile is not None and choice.profile.name != "team"
    assert choice.reason == "most_remaining"


def test_nothing_is_chosen_when_every_account_is_frozen(tmp_path: Path) -> None:
    """すべて凍結中なら、何も変えないこと。 / With everything frozen, nothing changes."""
    accounts = _with_team_frozen(tmp_path)
    accounts.profiles[0].frozen = True
    choice = choose_account(accounts, tmp_path, {}, None, {}, now=_NOW)
    assert choice.profile is None and choice.reason == "all_frozen"


_ACCOUNTS_CONFIG = """\
listen:
  port: 8787

accounts:
  # 個人用 / personal
  profiles:
    - name: default
      config_dir: ~/.claude
    - config_dir: ~/.claude-profiles/team  # 案件用 / for the client
      name: team
      projects:
        - ~/work/*
  selection: most_remaining
"""


def test_freezing_edits_only_the_frozen_line() -> None:
    """凍結は ``frozen: true`` を1行足すだけで、解除すると元の文面に戻ること。

    Comments survive, and ``name`` need not be on the dash line.
    """
    frozen = profiles.set_frozen_in_config_text(_ACCOUNTS_CONFIG, "team", True)
    assert "    - config_dir: ~/.claude-profiles/team  # 案件用 / for the client\n      frozen: true\n" in frozen
    import yaml

    loaded = Settings.model_validate(yaml.safe_load(frozen))
    assert [p.frozen for p in loaded.accounts.profiles] == [False, True]
    assert profiles.set_frozen_in_config_text(frozen, "team", False) == _ACCOUNTS_CONFIG


def test_freezing_an_unknown_profile_is_refused() -> None:
    """設定に無い名前は、推測せずに断ること。 / An unknown name is refused."""
    with pytest.raises(profiles.ConfigEditError):
        profiles.set_frozen_in_config_text(_ACCOUNTS_CONFIG, "nobody", True)


def test_account_freeze_and_unfreeze(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``account freeze`` / ``unfreeze`` が設定を書き換え、最後の1つの凍結は断ること。

    The commands edit the config; freezing the last usable account is refused.
    """
    import sys

    from claude_spillway import cli

    monkeypatch.setattr(profiles, "user_data_dir", lambda: tmp_path / "data")
    config = tmp_path / "config.yaml"
    config.write_text(_ACCOUNTS_CONFIG, encoding="utf-8")

    def run(*argv: str) -> None:
        monkeypatch.setattr(sys, "argv", ["claude-spillway", "account", *argv, "-c", str(config)])
        cli.main()

    def frozen_flags() -> list[bool]:
        return [p.frozen for p in Settings.load(config).accounts.profiles]

    run("freeze", "team")
    assert frozen_flags() == [False, True]
    with pytest.raises(SystemExit):
        run("freeze", "default")
    assert frozen_flags() == [False, True]
    run("unfreeze", "team")
    assert config.read_text(encoding="utf-8") == _ACCOUNTS_CONFIG


async def test_the_proxy_stops_watching_a_frozen_account(tmp_path: Path) -> None:
    """凍結を設定ファイルに書けば、再起動なしでステータスとquotaの確認から外れること。

    The running proxy re-reads the accounts section when the file changes.
    """
    import os

    config = tmp_path / "config.yaml"
    config.write_text(
        "accounts:\n  profiles:\n"
        f"    - name: personal\n      config_dir: {tmp_path / 'personal'}\n      organization_id: org-p\n"
        f"    - name: team\n      config_dir: {tmp_path / 'team'}\n      organization_id: org-t\n",
        encoding="utf-8",
    )
    settings = Settings.load(config)
    usage_calls: list[str] = []

    def anthropic_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/oauth/usage":
            usage_calls.append(request.headers.get("authorization", ""))
            return httpx.Response(404, json={})
        return httpx.Response(
            200,
            headers={
                "anthropic-ratelimit-unified-5h-utilization": "0.3",
                "anthropic-organization-id": "org-t",
            },
            json={"id": "msg"},
        )

    backends = ProxyBackends(
        settings,
        anthropic_transport=httpx.MockTransport(anthropic_handler),
        ollama_transport=httpx.MockTransport(lambda request: httpx.Response(404)),
    )
    app = create_app(settings, backends=backends, config_path=config)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await client.post(
            "/v1/messages",
            json={"model": "claude-opus-4", "messages": []},
            headers={"authorization": "Bearer t"},
        )
        assert [a["name"] for a in (await client.get("/_spillway/status")).json()["accounts"]] == ["team"]

        config.write_text(profiles.set_frozen_in_config_text(config.read_text(), "team", True))
        # 更新時刻の刻みが粗い環境でも変更として検知されるよう、時刻を進めておく。
        # Push the mtime forward, for filesystems with a coarse clock.
        stat = config.stat()
        os.utime(config, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10_000_000_000))

        assert (await client.get("/_spillway/status")).json()["accounts"] == []
        usage_calls.clear()
        await app.state.recovery_probe._probe_once()
        assert usage_calls == []
    await app.state.recovery_probe.stop()
    await backends.aclose()
