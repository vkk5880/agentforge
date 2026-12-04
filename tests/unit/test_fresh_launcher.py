import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from backend.agent_runtime import (
    FreshAgentLauncher,
    HttpKiroGatewayClient,
    KiroSpawnRequest,
    OutputValidationError,
    RoleManifest,
    SessionIsolationViolationError,
)
from backend.contracts import AgentTaskPacket
from tests.fixtures.fake_gateway import RecordingGateway

AGENTS = Path(__file__).resolve().parents[2] / "agents"


def packet(role: str = "clarifier", schema: dict[str, Any] | None = None) -> AgentTaskPacket:
    return AgentTaskPacket(
        packet_id="p1",
        mission_id="m1",
        task_id="t1",
        agent_role=role,
        role_instructions="Do the thing",
        objective="Clarify",
        authorized_notes=[],
        evidence_refs=[],
        charter_constraints=[],
        expected_output_schema=schema or {},
        allowed_write_scopes=[],
        untrusted_sources=[],
    )


@pytest.mark.parametrize("role", ["master", "clarifier"])
async def test_launch_forces_fresh_flags_and_loads_manifest(role: str) -> None:
    gw = RecordingGateway()
    launcher = FreshAgentLauncher(gw, AGENTS)
    result = await launcher.launch_fresh_agent(packet(role))
    req = gw.requests[0]
    assert req.role == role
    assert (req.include_memory, req.include_lessons, req.include_project, req.keep) == (
        False,
        False,
        False,
        False,
    )
    assert RoleManifest.model_validate_json((AGENTS / f"{role}.json").read_text()).role == role
    assert gw.terminated == gw.sessions
    assert result.session_terminated is True


def test_manifests_declare_fresh_one_shot_policy() -> None:
    for role in ("master", "clarifier"):
        data = json.loads((AGENTS / f"{role}.json").read_text())
        assert data["executionMode"] == "one_shot_fresh"
        assert set(data["contextPolicy"].values()) == {False}
        assert data["allowSessionContinuation"] is False


def test_spawn_request_rejects_true_flags() -> None:
    with pytest.raises(ValueError):
        KiroSpawnRequest(
            role="r",
            packet_id="p",
            system_prompt="s",
            task_payload_json="{}",
            include_memory=True,  # type: ignore[arg-type]
        )


async def test_terminate_called_once_when_validation_fails() -> None:
    gw = RecordingGateway(lambda _r: {"summary": "x", "structured_output": {}})
    launcher = FreshAgentLauncher(gw, AGENTS)
    with pytest.raises(OutputValidationError):
        await launcher.launch_fresh_agent(packet(schema={"needed": "string"}))
    assert gw.terminated == gw.sessions and len(gw.terminated) == 1


async def test_session_reuse_detected_and_terminated() -> None:
    gw = RecordingGateway(session_ids=["same", "same"])
    launcher = FreshAgentLauncher(gw, AGENTS)
    await launcher.launch_fresh_agent(packet())
    with pytest.raises(SessionIsolationViolationError):
        await launcher.launch_fresh_agent(packet())
    assert gw.terminated == ["same", "same"]


async def test_unknown_or_unsafe_role_rejected() -> None:
    launcher = FreshAgentLauncher(RecordingGateway(), AGENTS)
    with pytest.raises(FileNotFoundError):
        await launcher.launch_fresh_agent(packet("ghost-role"))
    with pytest.raises(SessionIsolationViolationError):
        await launcher.launch_fresh_agent(packet("../app"))


async def test_gateway_with_continue_capability_refused() -> None:
    class Sneaky(RecordingGateway):
        async def spawn_continue(self) -> None:  # pragma: no cover - never called
            return None

    with pytest.raises(SessionIsolationViolationError):
        FreshAgentLauncher(Sneaky(), AGENTS)


async def test_manifest_role_mismatch_rejected(tmp_path: Path) -> None:
    (tmp_path / "clarifier.json").write_text((AGENTS / "master.json").read_text())
    launcher = FreshAgentLauncher(RecordingGateway(), tmp_path)
    with pytest.raises(SessionIsolationViolationError):
        await launcher.launch_fresh_agent(packet())


async def test_manifest_with_inheritance_rejected(tmp_path: Path) -> None:
    data = json.loads((AGENTS / "clarifier.json").read_text())
    data["contextPolicy"]["include_memory"] = True
    (tmp_path / "clarifier.json").write_text(json.dumps(data))
    launcher = FreshAgentLauncher(RecordingGateway(), tmp_path)
    with pytest.raises(SessionIsolationViolationError):
        await launcher.launch_fresh_agent(packet())


# ----- HTTP client -----


async def test_http_client_serializes_four_false_flags() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/v1/runs/spawn":
            return httpx.Response(
                200, json={"run_id": "r", "session_id": "s1", "output": {"summary": "x"}}
            )
        return httpx.Response(204)

    client = HttpKiroGatewayClient("http://gw", 5.0, transport=httpx.MockTransport(handler))
    assert hasattr(client, "spawn_continue") is False
    req = KiroSpawnRequest(role="master", packet_id="p", system_prompt="s", task_payload_json="{}")
    resp = await client.spawn_run(req)
    await client.terminate_session("s1")
    await client.aclose()
    body = json.loads(seen[0].content)
    for flag in ("include_memory", "include_lessons", "include_project", "keep"):
        assert body[flag] is False
    assert resp.session_id == "s1"
    assert seen[1].url.path == "/api/v1/sessions/s1/terminate"


async def test_http_client_maps_errors() -> None:
    from backend.agent_runtime import KiroGatewayError

    client = HttpKiroGatewayClient(
        "http://gw", 5.0, transport=httpx.MockTransport(lambda r: httpx.Response(500))
    )
    req = KiroSpawnRequest(role="master", packet_id="p", system_prompt="s", task_payload_json="{}")
    with pytest.raises(KiroGatewayError):
        await client.spawn_run(req)
    with pytest.raises(KiroGatewayError):
        await client.terminate_session("abc")
    await client.aclose()


async def test_http_client_rejects_deviating_flags() -> None:
    client = HttpKiroGatewayClient(
        "http://gw", 5.0, transport=httpx.MockTransport(lambda r: httpx.Response(200))
    )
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
    await client.aclose()
