"""Contracts for disposable, fresh-session Kiro Crew worker runs."""

from decimal import Decimal
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from backend.contracts.mission import NonBlank

_FROZEN = ConfigDict(extra="forbid", strict=True, frozen=True)


class SpawnRunFlags(BaseModel):
    """All four switches are hard-locked to False (no inherited context, no kept session)."""

    model_config = _FROZEN

    include_memory: Literal[False] = False
    include_lessons: Literal[False] = False
    include_project: Literal[False] = False
    keep: Literal[False] = False


class AuthorizedNoteSlice(BaseModel):
    model_config = _FROZEN

    note_id: NonBlank
    path: NonBlank
    content: str


class UntrustedContentItem(BaseModel):
    model_config = _FROZEN

    source_id: NonBlank
    content: str
    origin: str = ""


def _check_scope(value: str) -> str:
    path = PurePosixPath(value)
    if value.startswith("/") or ".." in path.parts:
        raise ValueError(f"unsafe write scope: {value!r}")
    return value


WriteScope = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class AgentTaskPacket(BaseModel):
    model_config = _FROZEN

    packet_id: NonBlank
    mission_id: NonBlank
    task_id: NonBlank
    agent_role: NonBlank
    role_instructions: NonBlank
    objective: NonBlank
    authorized_notes: list[AuthorizedNoteSlice]
    evidence_refs: list[str]
    charter_constraints: list[str]
    expected_output_schema: dict[str, Any]
    allowed_write_scopes: list[WriteScope]
    untrusted_sources: list[UntrustedContentItem]

    @field_validator("allowed_write_scopes")
    @classmethod
    def _safe_scopes(cls, value: list[str]) -> list[str]:
        return [_check_scope(v) for v in value]


class AgentRunStatus(StrEnum):
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    NEEDS_INPUT = "NEEDS_INPUT"


class AgentExecutionResult(BaseModel):
    model_config = _FROZEN

    run_id: NonBlank
    packet_id: NonBlank
    mission_id: NonBlank
    task_id: NonBlank
    agent_role: NonBlank
    status: AgentRunStatus
    summary: NonBlank
    structured_output: dict[str, Any]
    artifacts_written: list[str]
    outstanding_items: list[str]
    spawn_flags: SpawnRunFlags
    session_terminated: Literal[True]
    credits: Decimal | None = Field(default=None, ge=0)
