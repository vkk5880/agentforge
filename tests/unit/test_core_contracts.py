from datetime import UTC, datetime
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from backend.contracts import (
    AgentExecutionResult,
    AgentRunStatus,
    AgentTaskPacket,
    MissionCharter,
    MissionStage,
    SpawnRunFlags,
)

FLAGS = ("include_memory", "include_lessons", "include_project", "keep")


def charter(**over: Any) -> MissionCharter:
    data: dict[str, Any] = {
        "mission_id": "m1",
        "version": 1,
        "title": "Shop",
        "raw_request": "Build a shop",
        "objective": "A shop",
        "requirements": ["cart"],
        "constraints": [],
        "acceptance_criteria": ["checkout works"],
        "stage": MissionStage.AWAITING_CHARTER_APPROVAL,
        "approved_at": None,
        "approved_by": None,
    }
    data.update(over)
    return MissionCharter(**data)


def packet(**over: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "packet_id": "p1",
        "mission_id": "m1",
        "task_id": "t1",
        "agent_role": "clarifier",
        "role_instructions": "Ask questions",
        "objective": "clarify",
        "authorized_notes": [],
        "evidence_refs": [],
        "charter_constraints": [],
        "expected_output_schema": {},
        "allowed_write_scopes": ["Research/AUTH/"],
        "untrusted_sources": [],
    }
    data.update(over)
    return data


def test_charter_valid_and_frozen() -> None:
    c = charter()
    with pytest.raises(ValidationError):
        c.title = "other"


def test_charter_rejects_version_zero_and_extras() -> None:
    with pytest.raises(ValidationError):
        charter(version=0)
    with pytest.raises(ValidationError):
        charter(conversation_history=[])


def test_charter_blank_fields_rejected() -> None:
    with pytest.raises(ValidationError):
        charter(title="  ")


def test_approved_requires_metadata() -> None:
    with pytest.raises(ValidationError):
        charter(stage=MissionStage.CHARTER_APPROVED)
    ok = charter(
        stage=MissionStage.CHARTER_APPROVED,
        approved_at=datetime.now(UTC),
        approved_by="alice",
    )
    assert ok.approved_by == "alice"


def test_awaiting_requires_requirements() -> None:
    with pytest.raises(ValidationError):
        charter(requirements=[])
    with pytest.raises(ValidationError):
        charter(acceptance_criteria=[])
    assert charter(stage=MissionStage.CLARIFYING, requirements=[]).requirements == []


def test_spawn_flags_default_false() -> None:
    f = SpawnRunFlags()
    assert [getattr(f, n) for n in FLAGS] == [False] * 4


@given(st.sets(st.sampled_from(FLAGS), min_size=1))
def test_spawn_flags_reject_true(names: set[str]) -> None:
    with pytest.raises(ValidationError):
        SpawnRunFlags(**{n: True for n in names})


def test_packet_rejects_extras() -> None:
    assert AgentTaskPacket(**packet()).agent_role == "clarifier"
    extras: list[dict[str, Any]] = [{"conversation_history": []}, {"spawn_continue": True}]
    for extra in extras:
        with pytest.raises(ValidationError):
            AgentTaskPacket(**packet(**extra))


def test_packet_rejects_traversal_and_blank() -> None:
    for scopes in (["../x/"], ["/abs/"], ["a/../b/"], [""]):
        with pytest.raises(ValidationError):
            AgentTaskPacket(**packet(allowed_write_scopes=scopes))
    with pytest.raises(ValidationError):
        AgentTaskPacket(**packet(packet_id=" "))


def result(**over: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "run_id": "r1",
        "packet_id": "p1",
        "mission_id": "m1",
        "task_id": "t1",
        "agent_role": "clarifier",
        "status": AgentRunStatus.COMPLETED,
        "summary": "done",
        "structured_output": {},
        "artifacts_written": [],
        "outstanding_items": [],
        "spawn_flags": SpawnRunFlags(),
        "session_terminated": True,
    }
    data.update(over)
    return data


def test_result_requires_termination() -> None:
    assert AgentExecutionResult(**result()).session_terminated is True
    with pytest.raises(ValidationError):
        AgentExecutionResult(**result(session_terminated=False))
