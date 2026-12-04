import json
from pathlib import Path
from typing import Any

import pytest

from backend.agent_runtime import (
    FreshAgentLauncher,
    KiroSpawnRequest,
    OutputValidationError,
    SessionIsolationViolationError,
    load_role_manifest,
)
from backend.contracts import AgentTaskPacket
from tests.fixtures.fake_gateway import RecordingGateway
from tests.fixtures.manifest_view import manifest_view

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
    assert load_role_manifest(AGENTS, role).role == role
    assert gw.terminated == gw.sessions
    assert result.session_terminated is True


def test_manifests_declare_fresh_one_shot_policy() -> None:
    for role in ("master", "clarifier"):
        data = manifest_view(AGENTS, role)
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
    data["contextPolicy"] = {"include_memory": True}
    (tmp_path / "clarifier.json").write_text(json.dumps(data))
    launcher = FreshAgentLauncher(RecordingGateway(), tmp_path)
    with pytest.raises(SessionIsolationViolationError):
        await launcher.launch_fresh_agent(packet())
