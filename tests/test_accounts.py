"""Tests for telling Claude accounts apart and tracking each one's quota.

Claudeアカウントの見分けと、アカウントごとのquota追跡のテスト。
"""

from __future__ import annotations

import dataclasses
import json
import time
from dataclasses import replace

import httpx
import pytest

from claude_spillway import i18n
from claude_spillway.accounts import (
    AccountRegistry,
    credential_fingerprint,
    parse_account_uuid,
)
from claude_spillway.backends import ProxyBackends
from claude_spillway.config import Settings
from claude_spillway.proxy_app import create_app
from claude_spillway.quota import (
    BackendMode,
    OllamaSnapshot,
    OllamaState,
    QuotaSnapshot,
    QuotaTracker,
)

_PERSONAL = "11111111-aaaa-4aaa-8aaa-111111111111"
_TEAM = "22222222-bbbb-4bbb-8bbb-222222222222"


def _body(account_uuid: str | None) -> dict:
    """A ``/v1/messages`` body carrying the account the way Claude Code does.

    Claude Codeと同じ形でアカウントを載せた ``/v1/messages`` の本文。
    """
    body: dict = {
        "model": "claude-opus-4-20260101",
        "max_tokens": 10,
        "messages": [{"role": "user", "content": "hi"}],
    }
    if account_uuid is not None:
        body["metadata"] = {
            "user_id": json.dumps(
                {"device_id": "d" * 64, "account_uuid": account_uuid, "session_id": "s-1"}
            )
        }
    return body


def _registry(max_accounts: int = 8) -> AccountRegistry:
    """A registry whose trackers share one Ollama state, as in the real app.

    実アプリと同じく、トラッカーが1つのOllama状態を共有する台帳。
    """
    state = OllamaState()
    return AccountRegistry(
        lambda: QuotaTracker(
            fallback_threshold_pct=10.0, recovery_threshold_pct=20.0, ollama_state=state
        ),
        max_accounts=max_accounts,
    )


# ----------------------------------------------------------------------
# 識別子の読み取り / reading the identity
# ----------------------------------------------------------------------


def test_account_uuid_is_read_from_the_json_user_id() -> None:
    assert parse_account_uuid(json.dumps(_body(_PERSONAL)).encode()) == _PERSONAL


def test_account_uuid_is_read_from_the_legacy_user_id() -> None:
    """古いClaude Codeの、アンダースコア区切りの形式も読めること。

    The underscore-joined format of older Claude Code versions is read too.
    """
    body = {"metadata": {"user_id": f"user_abc123_account_{_TEAM}_session_9f8e"}}
    assert parse_account_uuid(json.dumps(body).encode()) == _TEAM


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b"{}",
        json.dumps({"metadata": {"user_id": ""}}).encode(),
        # APIキー認証ではUUIDが空になる / the UUID is empty under API-key auth
        json.dumps({"metadata": {"user_id": json.dumps({"account_uuid": ""})}}).encode(),
    ],
)
def test_unreadable_identity_is_none(body: bytes) -> None:
    assert parse_account_uuid(body) is None


def test_fingerprint_never_contains_the_credential() -> None:
    """指紋から認証情報を読み戻せないこと(台帳やステータスに出るのは指紋だけ)。

    The fingerprint must not reveal the credential it was made from.
    """
    fingerprint = credential_fingerprint({"authorization": "Bearer secret-token"})
    assert fingerprint is not None
    assert "secret-token" not in fingerprint
    assert credential_fingerprint({}) is None


# ----------------------------------------------------------------------
# 台帳 / the registry
# ----------------------------------------------------------------------


def test_first_account_claims_the_startup_tracker() -> None:
    """最初のアカウントは起動時からあるトラッカーを引き取ること。

    アカウントが1つだけなら、区別を入れる前と同じ1つのトラッカーで動く。
    A single account keeps running on the one tracker that was always there.
    """
    registry = _registry()
    startup = registry.primary.tracker
    account = registry.resolve({"authorization": "Bearer a"}, lambda: _PERSONAL)
    assert account is not None
    assert account.tracker is startup
    assert len(registry.accounts) == 1


def test_a_refreshed_token_stays_with_its_account() -> None:
    """トークンが更新されても、同じアカウントとして追い続けること。

    A new token for a known account UUID lands on the same account.
    """
    registry = _registry()
    first = registry.resolve({"authorization": "Bearer old"}, lambda: _PERSONAL)
    again = registry.resolve({"authorization": "Bearer new"}, lambda: _PERSONAL)
    assert again is first
    assert len(registry.accounts) == 1


def test_two_accounts_get_a_tracker_each() -> None:
    registry = _registry()
    personal = registry.resolve({"authorization": "Bearer a"}, lambda: _PERSONAL)
    team = registry.resolve({"authorization": "Bearer b"}, lambda: _TEAM)
    assert personal is not None and team is not None
    assert personal is not team
    assert personal.tracker is not team.tracker
    assert {registry.label(personal), registry.label(team)} == {"11111111", "22222222"}


def test_unknown_credential_is_not_attributed_without_create() -> None:
    """推論以外のリクエストからはアカウントを作らないこと。

    既知の認証情報なら帰属させ、未知なら None を返す。
    Requests other than inference never start an account.
    """
    registry = _registry()
    assert registry.resolve({"authorization": "Bearer a"}, create=False) is None
    known = registry.resolve({"authorization": "Bearer a"}, lambda: _PERSONAL)
    assert registry.resolve({"authorization": "Bearer a"}, create=False) is known


def test_same_uuid_in_another_organization_becomes_its_own_account() -> None:
    """同じアカウントUUIDでも、組織が違えば別のアカウントとして分けること。

    The response's organization splits one UUID into an account per organization.
    """
    registry = _registry()
    first_headers = {"authorization": "Bearer org-a-token"}
    first = registry.resolve(first_headers, lambda: _PERSONAL)
    assert first is not None
    assert registry.confirm(first, first_headers, "org-a") is first

    # 別組織のトークン。UUIDが同じなので、まずは既存のアカウントと推測される。
    # A token of the other organization: guessed as the existing account at first.
    second_headers = {"authorization": "Bearer org-b-token"}
    guess = registry.resolve(second_headers, lambda: _PERSONAL)
    assert guess is first
    second = registry.confirm(guess, second_headers, "org-b")
    assert second is not first
    assert second.organization_id == "org-b"
    # 以後は推測ではなく、確定した紐づけで答える / answered from the binding from now on
    assert registry.resolve(second_headers, lambda: _PERSONAL) is second
    assert registry.label(first) != registry.label(second)


def test_refreshed_token_without_a_uuid_is_recognised_by_organization() -> None:
    """UUIDを送らないクライアントでも、トークン更新後に同じアカウントへ戻ること。

    Without a UUID a new token first looks like a new account; the response's
    organization folds it back into the known one.
    """
    registry = _registry()
    old = {"authorization": "Bearer old"}
    first = registry.confirm(registry.resolve(old, lambda: None), old, "org-a")

    new = {"authorization": "Bearer new"}
    provisional = registry.resolve(new, lambda: None)
    assert provisional is not first
    assert registry.confirm(provisional, new, "org-a") is first
    assert registry.accounts == [first]
    assert registry.resolve(new, create=False) is first
    # 表示名と識別子は組織から作られ、トークンが変わっても同じままである。
    # The label and id come from the organization, so they outlive the token.
    assert registry.label(first) == "org-org-a"
    assert first.id == "org:org-a"


@pytest.mark.parametrize("uuids", [(None, _PERSONAL), (_PERSONAL, None)])
def test_one_account_seen_with_and_without_a_uuid(uuids: tuple[str | None, str | None]) -> None:
    """UUIDの有無が混ざっても、同じ組織なら1つのアカウントとして数えること。

    A shared token carries no UUID until somebody signs in; it is still one account.
    """
    registry = _registry()
    old, new = {"authorization": "Bearer old"}, {"authorization": "Bearer new"}
    first = registry.confirm(registry.resolve(old, lambda: uuids[0]), old, "org-a")
    second = registry.confirm(registry.resolve(new, lambda: uuids[1]), new, "org-a")
    assert second is first and registry.accounts == [first]
    assert first.account_uuid == _PERSONAL
    assert registry.resolve(old, create=False) is registry.resolve(new, create=False) is first


def test_a_missing_uuid_is_not_guessed_among_several_members() -> None:
    """同じ組織に複数のUUIDがあれば、UUIDの無いリクエストをどれかに決めつけないこと。

    In a team, nothing says which member a request without a UUID belongs to.
    """
    registry = _registry()
    for token, uuid in (("a", _PERSONAL), ("b", _TEAM), ("c", None)):
        headers = {"authorization": f"Bearer {token}"}
        registry.confirm(registry.resolve(headers, lambda uuid=uuid: uuid), headers, "org-a")
    assert [account.account_uuid for account in registry.accounts] == [_PERSONAL, _TEAM, None]


def test_least_recently_used_account_is_dropped_over_the_cap() -> None:
    registry = _registry(max_accounts=2)
    first = registry.resolve({"authorization": "Bearer a"}, lambda: "uuid-a")
    registry.resolve({"authorization": "Bearer b"}, lambda: "uuid-b")
    registry.resolve({"authorization": "Bearer c"}, lambda: "uuid-c")
    assert len(registry.accounts) == 2
    assert first not in registry.accounts


def test_ollama_state_is_shared_by_every_account() -> None:
    """Ollamaの状態は1つで、どのアカウントからも同じものが見えること。

    One account's quota running out must not move the other, while what is
    learned about Ollama reaches both.
    """
    registry = _registry()
    personal = registry.resolve({"authorization": "Bearer a"}, lambda: _PERSONAL)
    team = registry.resolve({"authorization": "Bearer b"}, lambda: _TEAM)
    assert personal is not None and team is not None

    registry.observe_ollama(
        OllamaSnapshot(session_utilization=0.1, weekly_utilization=0.2, observed_at=0.0)
    )
    assert team.tracker.ollama_snapshot is personal.tracker.ollama_snapshot

    personal.tracker.note_anthropic_rate_limited()
    assert personal.tracker.mode is BackendMode.FALLBACK
    assert team.tracker.mode is BackendMode.ANTHROPIC

    # Ollamaが使えなくなれば、フォールバック中のアカウントも戻る。
    # Once Ollama cannot serve, the account in fallback comes back too.
    registry.mark_ollama_unavailable("no_allocation")
    assert personal.tracker.mode is BackendMode.ANTHROPIC
    assert team.tracker.ollama_unavailable_reason == "no_allocation"


# ----------------------------------------------------------------------
# プロキシ全体 / through the proxy
# ----------------------------------------------------------------------


@pytest.fixture
def settings() -> Settings:
    s = Settings.load(None)
    s.quota.fallback_threshold_pct = 10.0
    s.quota.recovery_threshold_pct = 20.0
    s.ollama.api_key = "test-ollama-key"
    s.model_mapping.default = "gpt-oss:120b"
    return s


def _ollama_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/api/tags":
        return httpx.Response(200, json={"models": [{"name": "gpt-oss:120b"}]})
    if request.url.path == "/api/usage":
        return httpx.Response(
            200, json={"limits": {"session": {"usage": 0.1}, "weekly": {"usage": 0.2}}}
        )
    return httpx.Response(200, json={"id": "msg_ollama"})


async def test_each_account_is_tracked_and_routed_on_its_own(settings: Settings) -> None:
    """1つのプロキシを通る2つのアカウントが、別々に追跡・経路選択されること。

    片方のquotaが尽きても、もう片方はAnthropicへ流れ続ける。
    Two accounts through one proxy: one running dry leaves the other on Anthropic.
    """
    # トークンごとに使用率を返す。個人は残り5%、チームは残り70%。
    # Utilization by token: personal has 5% left, team 70%.
    utilization = {"Bearer personal-token": "0.95", "Bearer team-token": "0.3"}
    organization = {"Bearer personal-token": "org-personal", "Bearer team-token": "org-team"}
    usage_calls: list[str] = []

    def anthropic_handler(request: httpx.Request) -> httpx.Response:
        token = request.headers["authorization"]
        if request.url.path == "/api/oauth/usage":
            usage_calls.append(token)
            return httpx.Response(404, json={})
        return httpx.Response(
            200,
            headers={
                "anthropic-ratelimit-unified-5h-utilization": utilization[token],
                "anthropic-organization-id": organization[token],
            },
            json={"id": "msg_anthropic"},
        )

    backends = ProxyBackends(
        settings,
        anthropic_transport=httpx.MockTransport(anthropic_handler),
        ollama_transport=httpx.MockTransport(_ollama_handler),
    )
    app = create_app(settings, backends=backends)
    personal = {"authorization": "Bearer personal-token"}
    team = {"authorization": "Bearer team-token"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        assert (await client.post("/v1/messages", json=_body(_PERSONAL), headers=personal)).json()[
            "id"
        ] == "msg_anthropic"
        assert (await client.post("/v1/messages", json=_body(_TEAM), headers=team)).json()[
            "id"
        ] == "msg_anthropic"

        # 個人は残り5%を観測したのでOllamaへ、チームはAnthropicのまま。
        # Personal saw 5% left and goes to Ollama; team stays on Anthropic.
        assert (await client.post("/v1/messages", json=_body(_PERSONAL), headers=personal)).json()[
            "id"
        ] == "msg_ollama"
        assert (await client.post("/v1/messages", json=_body(_TEAM), headers=team)).json()[
            "id"
        ] == "msg_anthropic"

        status = (await client.get("/_spillway/status")).json()

    by_uuid = {account["account_uuid"]: account for account in status["accounts"]}
    assert set(by_uuid) == {_PERSONAL, _TEAM}
    assert by_uuid[_PERSONAL]["mode"] == "fallback"
    assert by_uuid[_PERSONAL]["anthropic"]["utilization_5h"] == pytest.approx(0.95)
    assert by_uuid[_PERSONAL]["organization_id"] == "org-personal"
    assert by_uuid[_TEAM]["mode"] == "anthropic"
    assert by_uuid[_TEAM]["anthropic"]["utilization_5h"] == pytest.approx(0.3)
    # 最上位の値は直近に使われたアカウント(チーム)のもの。
    # The top-level values are those of the most recent account (team).
    assert status["mode"] == "anthropic"
    assert status["anthropic"]["utilization_5h"] == pytest.approx(0.3)
    # 認証情報はステータスに現れない / no credential in the status
    assert "personal-token" not in json.dumps(status)

    # 使用量の確認もアカウントごとに、それぞれのトークンで行われる。
    # The usage check runs once per account, each with its own token.
    await app.state.recovery_probe.stop()
    usage_calls.clear()
    await app.state.recovery_probe._probe_once()
    assert sorted(usage_calls) == ["Bearer personal-token", "Bearer team-token"]
    await backends.aclose()


async def test_status_lists_no_account_before_any_traffic(settings: Settings) -> None:
    backends = ProxyBackends(
        settings,
        anthropic_transport=httpx.MockTransport(lambda request: httpx.Response(404)),
        ollama_transport=httpx.MockTransport(_ollama_handler),
    )
    app = create_app(settings, backends=backends)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        status = (await client.get("/_spillway/status")).json()
    assert status["accounts"] == []
    assert status["mode"] == "anthropic"
    await backends.aclose()


async def test_expired_stashed_token_rests_until_the_next_request(settings: Settings) -> None:
    """控えたトークンが失効したら、次のリクエストが来るまで確認を休むこと。

    A 401 from the usage endpoint drops the stashed credential instead of
    retrying it, and a new credential starts the checks again.
    """
    calls: list[str] = []

    def anthropic_handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers["authorization"])
        if request.headers["authorization"] == "Bearer expired":
            return httpx.Response(401, json={})
        return httpx.Response(200, json={"five_hour": {"utilization": 40.0}})

    backends = ProxyBackends(
        settings,
        anthropic_transport=httpx.MockTransport(anthropic_handler),
        ollama_transport=httpx.MockTransport(_ollama_handler),
    )
    app = create_app(settings, backends=backends)
    probe = app.state.recovery_probe
    registry = app.state.accounts

    def capture(token: str) -> None:
        # プロキシと同じ順序: アカウントを特定してから、そのアカウントに控える。
        # The proxy's own order: work out the account, then stash on it.
        headers = {"authorization": token}
        probe.capture_auth_headers(headers, registry.resolve(headers, lambda: _PERSONAL))

    capture("Bearer expired")
    await probe.stop()

    await probe._probe_once()
    await probe._probe_once()
    assert calls == ["Bearer expired"]

    capture("Bearer fresh")
    await probe.stop()
    await probe._probe_once()
    assert calls[-1] == "Bearer fresh"
    assert app.state.tracker.last_snapshot.utilization_5h == pytest.approx(0.4)
    await backends.aclose()


# ----------------------------------------------------------------------
# TUI
# ----------------------------------------------------------------------


def test_monitor_shows_a_table_per_account() -> None:
    from rich.console import Console

    from claude_spillway.monitor import _build_renderable

    def account(label: str, mode: str, used: float) -> dict:
        return {
            "label": label,
            "mode": mode,
            "anthropic": {"utilization_5h": used, "observed_at": 1700000000.0},
        }

    data = {
        "mode": "anthropic",
        "anthropic": {"utilization_5h": 0.3, "observed_at": 1700000000.0},
        "accounts": [account("11111111", "fallback", 0.95), account("22222222", "anthropic", 0.3)],
        "ollama": {"available": False, "unavailable_reason": "no_allocation"},
        "thresholds": {"fallback_pct": 10.0, "recovery_pct": 20.0},
    }
    i18n.set_language("en")
    try:
        console = Console(record=True, width=100)
        console.print(_build_renderable(data, "http://x/status", "http://x/", None))
        text = console.export_text()
    finally:
        i18n.set_language(None)
    assert "Anthropic quota · 11111111" in text
    assert "Anthropic quota · 22222222" in text
    assert "11111111: OLLAMA (fallback)" in text
    assert "22222222: ANTHROPIC" in text


async def test_a_rejected_credential_does_not_wipe_the_reading(settings: Settings) -> None:
    """認証に失敗した応答で、直前の残量の観測値を消さないこと。

    401 にはquotaの情報が無い。取り込むと、アカウントの残量が不明に戻ってしまう。
    """

    def anthropic_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/oauth/usage":
            return httpx.Response(404, json={})
        if request.headers["authorization"] == "Bearer stale":
            return httpx.Response(401, json={"error": {"message": "expired"}})
        return httpx.Response(
            200,
            headers={
                "anthropic-ratelimit-unified-5h-utilization": "0.3",
                "anthropic-organization-id": "org-personal",
            },
            json={"id": "msg"},
        )

    backends = ProxyBackends(
        settings,
        anthropic_transport=httpx.MockTransport(anthropic_handler),
        ollama_transport=httpx.MockTransport(_ollama_handler),
    )
    app = create_app(settings, backends=backends)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        good = {"authorization": "Bearer good"}
        await client.post("/v1/messages", json=_body(_PERSONAL), headers=good)
        rejected = await client.post(
            "/v1/messages", json=_body(_PERSONAL), headers={"authorization": "Bearer stale"}
        )
        assert rejected.status_code == 401
        status = (await client.get("/_spillway/status")).json()
    await app.state.recovery_probe.stop()
    assert [a["anthropic"]["utilization_5h"] for a in status["accounts"]] == [pytest.approx(0.3)]
    # 拒否された認証情報は、プローブ用に控えられていない / the rejected credential is not stashed
    assert app.state.accounts.primary.captured_headers["authorization"] == "Bearer good"
    await backends.aclose()


# ----------------------------------------------------------------------
# 観測値の保存と復元 / saving and restoring readings
# ----------------------------------------------------------------------


def _reading(used_5h: float, reset_5h: float, used_7d: float, reset_7d: float, at: float):
    from claude_spillway.quota import QuotaSnapshot

    return QuotaSnapshot(
        utilization_5h=used_5h,
        utilization_7d=used_7d,
        requests_remaining_ratio=None,
        tokens_remaining_ratio=None,
        observed_at=at,
        reset_5h=reset_5h,
        reset_7d=reset_7d,
        utilization_7d_fable=0.4,
        reset_7d_fable=reset_7d,
        observed_at_7d_fable=at,
    )


def test_readings_survive_a_restart_and_elapsed_windows_count_as_full() -> None:
    """再起動をまたいで観測値が復元され、リセット時刻を過ぎた窓は回復済みになること。

    5時間窓は停止中にリセット時刻を過ぎた(回復済み)。週次窓とFableの枠はまだ続いている。
    保存内容に認証情報は含まれない。
    """
    now = 1_800_000_000.0
    before = _registry()
    headers = {"authorization": "Bearer secret-token"}
    account = before.confirm(before.resolve(headers, lambda: None), headers, "org-a")
    account.captured_headers["authorization"] = "Bearer secret-token"
    account.tracker.observe(_reading(0.9, now - 60, 0.3, now + 86400, now - 3600))

    state = json.loads(json.dumps(before.export_state()))
    assert "secret-token" not in json.dumps(state)
    assert credential_fingerprint(headers) not in json.dumps(state)

    after = _registry()
    assert after.restore_state(state, now) == 1
    restored = after.primary
    snapshot = restored.tracker.last_snapshot
    assert restored.organization_id == "org-a" and restored.identified
    assert snapshot.utilization_5h == 0.0 and snapshot.reset_5h is None
    assert snapshot.utilization_7d == pytest.approx(0.3) and snapshot.reset_7d == now + 86400
    assert snapshot.utilization_7d_fable == pytest.approx(0.4)
    # 観測時刻は元のまま(いつの値かが分かるように) / the observation time is kept
    assert snapshot.observed_at == now - 3600
    assert restored.captured_headers == {}


def test_a_restored_account_is_picked_up_by_its_next_request() -> None:
    """復元したアカウントが、再起動後の最初の通信で同じアカウントとして引き継がれること。

    UUIDを運ばないクライアントでも、応答の組織で対応付く。二重に数えない。
    """
    now = time.time()
    before = _registry()
    old = {"authorization": "Bearer before-restart"}
    before.confirm(before.resolve(old, lambda: None), old, "org-a").tracker.observe(
        _reading(0.5, now + 600, 0.3, now + 86400, now)
    )
    after = _registry()
    after.restore_state(before.export_state())
    restored = after.primary

    new = {"authorization": "Bearer after-restart"}
    assert after.confirm(after.resolve(new, lambda: None), new, "org-a") is restored
    assert after.accounts == [restored]


def test_an_account_saved_twice_is_joined_on_restore() -> None:
    """0.11.1 までの版が2件に分けて保存した1つのアカウントを、復元時にまとめること。

    新しい方の観測値を採り、Fableの枠はそれを後に観測した方から採る。
    """
    now = 1_800_000_000.0
    week = now + 86400

    def entry(uuid: str | None, organization: str, reading: QuotaSnapshot) -> dict:
        return {
            "account_uuid": uuid,
            "organization_id": organization,
            "last_request_at": reading.observed_at,
            "snapshot": dataclasses.asdict(reading),
        }

    old = _reading(0.1, now + 600, 0.2, week, now - 900)
    new = dataclasses.replace(
        _reading(0.5, now + 600, 0.6, week, now - 60),
        utilization_7d_fable=0.9,
        observed_at_7d_fable=now - 5000,
    )
    state = {
        "accounts": [
            entry(None, "org-a", old),
            entry(_TEAM, "org-b", old),
            entry(_PERSONAL, "org-a", new),
        ]
    }
    registry = _registry()
    assert registry.restore_state(state, now) == 2
    joined, other = registry.accounts
    assert (joined.account_uuid, joined.organization_id) == (_PERSONAL, "org-a")
    assert joined.last_request_at == now - 60 and other.account_uuid == _TEAM
    snapshot = joined.tracker.last_snapshot
    assert snapshot.utilization_5h == pytest.approx(0.5)
    assert snapshot.utilization_7d_fable == pytest.approx(old.utilization_7d_fable)

    # 組織内にUUIDが複数あれば、どれのものか決められないので、まとめない。
    # Several UUIDs in the organization: left alone.
    state["accounts"][1]["organization_id"] = "org-a"
    assert _registry().restore_state(state, now) == 3


def test_unusable_saved_state_is_ignored() -> None:
    """壊れた保存内容や古すぎる観測値は、黙って捨てること(起動を妨げない)。

    Garbage and readings past the age limit are dropped without raising.
    """
    now = time.time()
    registry = _registry()
    ancient = {"observed_at": now - 40 * 86400, "utilization_5h": 0.5}
    assert registry.restore_state({"accounts": "nope"}) == 0
    assert registry.restore_state({}) == 0
    assert (
        registry.restore_state(
            {
                "accounts": [
                    {"organization_id": "org-a", "snapshot": ancient},
                    {"organization_id": "org-b", "snapshot": {"utilization_5h": "x"}},
                    {"snapshot": {"observed_at": now}},
                    "garbage",
                ]
            }
        )
        == 0
    )
    assert len(registry.accounts) == 1 and not registry.primary.identified


def test_an_idle_account_leaves_fallback_once_its_window_has_reset() -> None:
    """更新されないままフォールバックに残ったアカウントが、窓のリセット後に戻ること。

    控えたトークンが失効すると残量を読み直せないが、リセット時刻は分かっている。
    """
    now = time.time()
    registry = _registry()
    registry.observe_ollama(
        OllamaSnapshot(session_utilization=0.1, weekly_utilization=0.2, observed_at=now)
    )
    tracker = registry.primary.tracker
    tracker.observe(_reading(0.97, now + 100, 0.2, now + 86400, now))
    assert tracker.mode is BackendMode.FALLBACK
    assert tracker.roll_over(now + 50) is BackendMode.FALLBACK
    assert tracker.roll_over(now + 101) is BackendMode.ANTHROPIC


async def test_an_exhausted_ollama_is_used_again_after_its_reset(settings: Settings) -> None:
    """観測が止まっていても、Ollamaの窓のリセット後はフェイルオーバーできること。

    ollama.comのセッションが失効すると新しい観測は来ないが、リセット時刻は分かっている。
    With no new Ollama reading coming in, its known reset time still ends the exhaustion.
    """

    def anthropic_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers=headers, json={"id": "msg"})

    headers = {
        "anthropic-ratelimit-unified-5h-utilization": "0.97",
        "anthropic-ratelimit-unified-5h-reset": str(int(time.time()) + 3600),
    }
    backends = ProxyBackends(
        settings,
        anthropic_transport=httpx.MockTransport(anthropic_handler),
        # 新しい使用率は取れない / no fresh utilization to be had
        ollama_transport=httpx.MockTransport(lambda _: httpx.Response(200, json={})),
    )
    app = create_app(settings, backends=backends)
    registry = app.state.accounts
    now = time.time()
    exhausted = OllamaSnapshot(
        session_utilization=1.0,
        weekly_utilization=0.2,
        observed_at=now,
        session_reset=now + 60,
        weekly_reset=now + 86400,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        registry.observe_ollama(exhausted)
        for _ in range(2):
            await client.post("/v1/messages", json=_body(_PERSONAL), headers={"authorization": "Bearer t"})
        # Ollamaが枯渇している間は、残量の少ないAnthropicに留まる。
        # While Ollama is exhausted, stay on an Anthropic that is running low.
        assert registry.current.tracker.mode is BackendMode.ANTHROPIC

        registry.observe_ollama(replace(exhausted, session_reset=now - 1))
        await client.post("/v1/messages", json=_body(_PERSONAL), headers={"authorization": "Bearer t"})
        assert registry.current.tracker.mode is BackendMode.FALLBACK
        ollama = (await client.get("/_spillway/status")).json()["ollama"]
    assert ollama["session_utilization"] == 0.0
    assert ollama["weekly_utilization"] == pytest.approx(0.2)
    await app.state.recovery_probe.stop()
    await backends.aclose()


async def test_the_proxy_shows_restored_accounts_before_any_traffic(settings: Settings) -> None:
    """プロキシを作り直した直後、通信が無くても前回のアカウントが残量付きで出ること。

    The readings saved by one app instance are shown by the next, with no request.
    """

    def anthropic_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "anthropic-ratelimit-unified-5h-utilization": "0.3",
                "anthropic-ratelimit-unified-5h-reset": str(int(time.time()) + 3600),
                "anthropic-organization-id": "org-personal",
            },
            json={"id": "msg"},
        )

    def make_app():
        backends = ProxyBackends(
            settings,
            anthropic_transport=httpx.MockTransport(anthropic_handler),
            ollama_transport=httpx.MockTransport(_ollama_handler),
        )
        return create_app(settings, backends=backends), backends

    app, backends = make_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        await client.post(
            "/v1/messages", json=_body(_PERSONAL), headers={"authorization": "Bearer t"}
        )
    await app.state.recovery_probe.stop()
    await backends.aclose()

    app, backends = make_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        status = (await client.get("/_spillway/status")).json()
    assert [(a["account_uuid"], a["anthropic"]["utilization_5h"]) for a in status["accounts"]] == [
        (_PERSONAL, pytest.approx(0.3))
    ]
    await backends.aclose()
