"""The Kiro Crew gateway adapter against an HTTP emulation of the real API shape."""

import hashlib
import hmac
import json
from decimal import Decimal
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from backend.agent_runtime import (
    HttpKiroGatewayClient,
    KiroGatewayError,
    KiroSpawnRequest,
    SessionIsolationViolationError,
    agent_name_for_role,
)
from backend.agent_runtime.kiro_bridge import (
    parse_credits,
    parse_result_json,
    verify_origin_proof,
)
from backend.config import Settings
from tests.fixtures.fake_kiro_crew import FakeKiroCrew

ORIGIN = "http://gw:5476"
FLAGS = ("include_memory", "include_lessons", "include_project", "keep")


def _output(_: KiroSpawnRequest) -> dict[str, Any]:
    return {"summary": "done", "structured_output": {"ok": True}}


def _request(role: str = "master") -> KiroSpawnRequest:
    return KiroSpawnRequest(
        role=role, packet_id="p1", system_prompt="be brief", task_payload_json='{"objective": "x"}'
    )


def _client(
    fake: FakeKiroCrew,
    timeout: float = 5.0,
    secret: str = "test-secret",
    origin_proof: str | None = None,
    **kwargs: Any,
) -> HttpKiroGatewayClient:
    return HttpKiroGatewayClient(
        ORIGIN,
        timeout,
        transport=httpx.ASGITransport(app=fake.app),
        app_name="agentforge",
        proxy_secret=secret,
        origin_proof=origin_proof,
        **kwargs,
    )


async def test_spawn_flow_exchanges_token_spawns_polls_and_deletes() -> None:
    fake = FakeKiroCrew(_output)
    client = _client(fake, model="auto", max_turns=7)
    raw = await client.spawn_run(_request())
    await client.terminate_session(raw.session_id)
    await client.aclose()
    assert raw.output["summary"] == "done"
    assert raw.run_id == raw.session_id
    assert fake.token_exchanges == 1
    assert [m for m, _ in fake.requested_paths][0] == "POST"
    assert fake.requested_paths[0][1] == "/api/apps/agentforge/token"
    assert fake.deleted == [raw.session_id]
    body = fake.spawn_bodies[0]
    assert body["agent"] == agent_name_for_role("agentforge", "master") == "agentforge--master"
    assert body["silent"] is True
    assert body["model"] == "auto" and body["max_turns"] == 7
    assert "be brief" in body["task"] and '{"objective": "x"}' in body["task"]


async def test_every_spawn_sends_four_false_flags() -> None:
    fake = FakeKiroCrew(_output)
    client = _client(fake)
    for role in ("master", "clarifier", "verifier"):
        raw = await client.spawn_run(_request(role))
        await client.terminate_session(raw.session_id)
    await client.aclose()
    assert len(fake.spawn_bodies) == 3
    for body in fake.spawn_bodies:
        for flag in FLAGS:
            assert body[flag] is False
    assert len(fake.deleted) == 3 and not fake.runs


async def test_token_is_reused_until_it_nears_expiry() -> None:
    now = [0.0]
    fake = FakeKiroCrew(_output, token_ttl=100.0)
    client = _client(fake, clock=lambda: now[0])
    first = await client.spawn_run(_request())
    await client.terminate_session(first.session_id)
    assert fake.token_exchanges == 1
    now[0] = 60.0  # inside expires_in minus the safety margin
    second = await client.spawn_run(_request())
    await client.terminate_session(second.session_id)
    assert fake.token_exchanges == 1
    now[0] = 80.0  # past the refresh point, before the real expiry
    third = await client.spawn_run(_request())
    await client.terminate_session(third.session_id)
    assert fake.token_exchanges == 2
    await client.aclose()


async def test_401_triggers_one_re_exchange_then_succeeds() -> None:
    fake = FakeKiroCrew(_output)
    client = _client(fake)
    first = await client.spawn_run(_request())
    await client.terminate_session(first.session_id)
    fake.expire_tokens()
    second = await client.spawn_run(_request())
    await client.terminate_session(second.session_id)
    await client.aclose()
    assert fake.token_exchanges == 2
    assert len(fake.deleted) == 2


async def test_persistent_401_is_an_error_after_one_retry() -> None:
    fake = FakeKiroCrew(_output)
    client = _client(fake)
    original = fake.tokens

    class _Rejecting(set[str]):
        def __contains__(self, item: object) -> bool:
            return False

    fake.tokens = _Rejecting(original)
    with pytest.raises(KiroGatewayError):
        await client.spawn_run(_request())
    assert fake.token_exchanges == 2
    await client.aclose()


async def test_wrong_secret_fails_token_exchange() -> None:
    fake = FakeKiroCrew(_output)
    client = _client(fake, secret="not-the-secret")
    with pytest.raises(KiroGatewayError, match="token exchange"):
        await client.spawn_run(_request())
    assert fake.spawn_bodies == []
    await client.aclose()


async def test_missing_credentials_are_refused_without_a_request() -> None:
    fake = FakeKiroCrew(_output)
    client = _client(fake, secret="")
    with pytest.raises(KiroGatewayError, match="required"):
        await client.spawn_run(_request())
    assert fake.requested_paths == []
    await client.aclose()


async def test_token_is_sent_as_port_scoped_cookie() -> None:
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"token": "abc", "expires_in": 3600})
        return httpx.Response(
            200,
            json={
                "id": "r1",
                "done": True,
                "outcome": "completed",
                "result": json.dumps({"summary": "s"}),
            },
        )

    client = HttpKiroGatewayClient(
        ORIGIN,
        5.0,
        transport=httpx.MockTransport(handler),
        app_name="agentforge",
        proxy_secret="s",
    )
    await client.spawn_run(_request())
    await client.aclose()
    assert seen[0].headers["X-App-Secret"] == "s"
    assert seen[1].headers["Cookie"] == "mc_token_5476=abc"


async def test_gateway_rejects_spawn_without_an_own_agent() -> None:
    fake = FakeKiroCrew(_output)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fake.app), base_url=ORIGIN
    ) as http:
        exchanged = await http.post(
            "/api/apps/agentforge/token", headers={"X-App-Secret": "test-secret"}
        )
        cookie = {"Cookie": f"mc_token_5476={exchanged.json()['token']}"}
        for body in ({"task": "t"}, {"task": "t", "agent": "someone-else--x"}):
            rejected = await http.post("/api/spawn", json=body, headers=cookie)
            assert rejected.status_code == 400
            assert rejected.json()["code"] == "spawn_rejected"
        assert (await http.post("/api/spawn", json={"task": "t"})).status_code == 401


async def test_timeout_cancels_the_run_and_raises() -> None:
    fake = FakeKiroCrew(_output)
    fake.hang = True
    client = _client(fake, timeout=0.3)
    with pytest.raises(KiroGatewayError, match="did not finish"):
        await client.spawn_run(_request())
    await client.aclose()
    assert len(fake.deleted) == 1 and not fake.runs


async def test_failed_outcome_is_an_error_and_the_run_is_deleted() -> None:
    def boom(_: KiroSpawnRequest) -> dict[str, Any]:
        raise RuntimeError("agent crashed")

    fake = FakeKiroCrew(boom)
    client = _client(fake)
    with pytest.raises(KiroGatewayError, match="failed"):
        await client.spawn_run(_request())
    await client.aclose()
    assert len(fake.deleted) == 1


async def test_stopped_outcome_is_an_error() -> None:
    fake = FakeKiroCrew(_output)
    fake.forced_outcome = "stopped"
    fake.forced_result = json.dumps({"summary": "s"})
    client = _client(fake)
    with pytest.raises(KiroGatewayError, match="stopped"):
        await client.spawn_run(_request())
    await client.aclose()
    assert len(fake.deleted) == 1


async def test_non_json_result_is_an_error_and_the_run_is_deleted() -> None:
    fake = FakeKiroCrew(_output)
    fake.forced_result = "I could not produce JSON, sorry."
    client = _client(fake)
    with pytest.raises(KiroGatewayError, match="not valid JSON"):
        await client.spawn_run(_request())
    await client.aclose()
    assert len(fake.deleted) == 1


async def test_fenced_json_result_is_accepted() -> None:
    fake = FakeKiroCrew(_output)
    fake.forced_result = '```json\n{"summary": "fenced"}\n```'
    client = _client(fake)
    raw = await client.spawn_run(_request())
    await client.terminate_session(raw.session_id)
    await client.aclose()
    assert raw.output == {"summary": "fenced"}


def test_parse_result_json_rules() -> None:
    assert parse_result_json('  {"a": 1}  ') == {"a": 1}
    assert parse_result_json('```\n{"a": 1}\n```') == {"a": 1}
    for bad in ("[1, 2]", "text", '```json\n```json\n{"a": 1}\n```\n```', '"str"'):
        with pytest.raises(KiroGatewayError):
            parse_result_json(bad)


def test_origin_proof_helper_uses_hmac_sha256_hex() -> None:
    proof = hmac.new(b"sec", ORIGIN.encode(), hashlib.sha256).hexdigest()
    assert verify_origin_proof(ORIGIN, "sec", proof)
    assert not verify_origin_proof(ORIGIN, "sec", "0" * 64)
    assert not verify_origin_proof("http://evil:1", "sec", proof)


async def test_origin_proof_match_allows_exchange() -> None:
    fake = FakeKiroCrew(_output)
    proof = hmac.new(b"test-secret", ORIGIN.encode(), hashlib.sha256).hexdigest()
    client = _client(fake, origin_proof=proof)
    raw = await client.spawn_run(_request())
    await client.terminate_session(raw.session_id)
    await client.aclose()
    assert fake.token_exchanges == 1


async def test_self_managed_flow_registers_then_exchanges_without_origin_proof() -> None:
    """A self-managed backend gets its secret from POST /api/apps/register and has no proof."""
    fake = FakeKiroCrew(_output)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fake.app), base_url=ORIGIN
    ) as http:
        incomplete = await http.post("/api/apps/register", json={"name": "agentforge"})
        first = await http.post(
            "/api/apps/register",
            json={"name": "agentforge", "version": "0.1.0", "displayName": "AgentForge"},
        )
        again = await http.post(
            "/api/apps/register",
            json={"name": "agentforge", "version": "0.1.0", "displayName": "AgentForge"},
        )
    assert incomplete.status_code == 400
    assert first.status_code == 201 and again.status_code == 201
    secret = first.json()["secret"]
    assert secret == again.json()["secret"]
    client = _client(fake, secret=secret, origin_proof=None)
    raw = await client.spawn_run(_request())
    await client.terminate_session(raw.session_id)
    await client.aclose()
    assert fake.token_exchanges == 1


async def test_origin_proof_mismatch_never_sends_the_secret() -> None:
    fake = FakeKiroCrew(_output)
    client = _client(fake, origin_proof="0" * 64)
    with pytest.raises(KiroGatewayError, match="origin proof"):
        await client.spawn_run(_request())
    assert fake.requested_paths == []
    await client.aclose()


async def test_no_continue_capability_or_request() -> None:
    fake = FakeKiroCrew(_output)
    client = _client(fake)
    assert not hasattr(client, "spawn_continue")
    assert not [n for n in dir(client) if "continue" in n.lower()]
    raw = await client.spawn_run(_request())
    await client.terminate_session(raw.session_id)
    await client.aclose()
    assert fake.requested_paths
    assert not [p for _, p in fake.requested_paths if "continue" in p or "release" in p]


async def test_terminate_session_maps_gateway_errors() -> None:
    fake = FakeKiroCrew(_output)
    client = _client(fake)
    with pytest.raises(KiroGatewayError):
        await client.terminate_session("run-unknown")
    await client.aclose()


async def test_http_error_on_spawn_maps_to_gateway_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"token": "t", "expires_in": 60})
        return httpx.Response(500)

    client = HttpKiroGatewayClient(
        ORIGIN,
        5.0,
        transport=httpx.MockTransport(handler),
        app_name="agentforge",
        proxy_secret="s",
    )
    with pytest.raises(KiroGatewayError):
        await client.spawn_run(_request())
    await client.aclose()


async def test_deviating_flags_are_refused_before_any_request() -> None:
    fake = FakeKiroCrew(_output)
    client = _client(fake)
    req = KiroSpawnRequest.model_construct(
        role="r",
        packet_id="p",
        system_prompt="s",
        task_payload_json="{}",
        include_memory=True,  # type: ignore[arg-type]
        include_lessons=False,
        include_project=False,
        keep=False,
    )
    with pytest.raises(SessionIsolationViolationError):
        await client.spawn_run(req)
    assert fake.requested_paths == []
    await client.aclose()


def test_from_settings_reads_credentials_and_secret_is_not_exposed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KIROCREW_APP_NAME", "forge-two")
    monkeypatch.setenv("KIROCREW_PROXY_SECRET", "s3cret-value")
    monkeypatch.setenv("KIROCREW_GATEWAY_ORIGIN", "http://127.0.0.1:6000")
    settings = Settings()
    assert settings.kiro_app_name == "forge-two"
    assert isinstance(settings.kiro_proxy_secret, SecretStr)
    assert "s3cret-value" not in repr(settings) and "s3cret-value" not in str(settings)
    assert settings.effective_gateway_url == "http://127.0.0.1:6000"
    client = HttpKiroGatewayClient.from_settings(settings)
    assert client._cookie_name == "mc_token_6000"


def test_settings_defaults_use_the_real_gateway_port(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("KIROCREW_APP_NAME", "AGENTFORGE_KIRO_GATEWAY_URL"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings()
    assert settings.kiro_gateway_url == "http://localhost:5476"
    assert settings.kiro_app_name == "agentforge"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (12, Decimal("12")),
        (0.5, Decimal("0.5")),
        ("3.25", Decimal("3.25")),
        (None, None),
        (True, None),
        (-1, None),
        ("abc", None),
        ("NaN", None),
        ({"x": 1}, None),
    ],
)
def test_parse_credits(value: object, expected: Decimal | None) -> None:
    assert parse_credits(value) == expected


async def test_spawn_run_returns_the_credits_the_gateway_reports() -> None:
    fake = FakeKiroCrew(_output)
    fake.credits = 1.5
    client = _client(fake)
    raw = await client.spawn_run(_request())
    assert raw.credits == Decimal("1.5")
    fake.credits = None
    assert (await client.spawn_run(_request())).credits is None
    await client.aclose()
