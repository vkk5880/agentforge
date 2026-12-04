"""Builds fresh clarifier/master packets from persisted state and parses their output."""

from collections.abc import Sequence
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from backend.contracts import (
    AgentExecutionResult,
    AgentTaskPacket,
    AuthorizedNoteSlice,
    ClarificationQuestion,
)

CLARIFIER_SCHEMA: dict[str, Any] = {"questions": "array", "ready_for_charter": "boolean"}
CHARTER_SCHEMA: dict[str, Any] = {
    "objective": "string",
    "requirements": "array",
    "constraints": "array",
    "acceptance_criteria": "array",
    "assumptions": "array",
}

_CLARIFIER_INSTRUCTIONS = (
    "Review the request and the answered clarification notes. Return only the questions that "
    "are still genuinely blocking, or none when the request is clear enough for a charter."
)
_MASTER_INSTRUCTIONS = (
    "Synthesize the mission charter (objective, requirements, constraints, acceptance criteria) "
    "from the request and the clarification notes. List every assumption explicitly."
)
_FORCE_ASSUMPTIONS = (
    " The clarification round limit is reached: do not ask more questions. Resolve every "
    "remaining unknown with an explicit documented assumption."
)


class ClarificationDraftResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    questions: list[ClarificationQuestion]
    ready_for_charter: bool


class CharterDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    objective: str
    requirements: list[str]
    constraints: list[str]
    acceptance_criteria: list[str]
    assumptions: list[str]


class AnsweredTurn(BaseModel):
    """A persisted question and its answer (answer is None while pending)."""

    model_config = ConfigDict(frozen=True)

    round_number: int
    question: str
    answer: str | None


class ClarificationCoordinator:
    """Pure packet builder. Every call produces a brand-new packet; nothing is resumed."""

    def build_clarifier_packet(
        self,
        *,
        mission_id: str,
        raw_request: str,
        constraints: Sequence[str],
        turns: Sequence[AnsweredTurn],
        round_number: int,
    ) -> AgentTaskPacket:
        return self._packet(
            "clarifier",
            mission_id,
            raw_request,
            constraints,
            turns,
            round_number,
            _CLARIFIER_INSTRUCTIONS,
            CLARIFIER_SCHEMA,
        )

    def build_master_packet(
        self,
        *,
        mission_id: str,
        raw_request: str,
        constraints: Sequence[str],
        turns: Sequence[AnsweredTurn],
        round_number: int,
        force_assumptions: bool,
    ) -> AgentTaskPacket:
        text = _MASTER_INSTRUCTIONS + (_FORCE_ASSUMPTIONS if force_assumptions else "")
        return self._packet(
            "master",
            mission_id,
            raw_request,
            constraints,
            turns,
            round_number,
            text,
            CHARTER_SCHEMA,
        )

    @staticmethod
    def _packet(
        role: str,
        mission_id: str,
        raw_request: str,
        constraints: Sequence[str],
        turns: Sequence[AnsweredTurn],
        round_number: int,
        instructions: str,
        schema: dict[str, Any],
    ) -> AgentTaskPacket:
        notes = [
            AuthorizedNoteSlice(
                note_id=f"clarification-r{t.round_number}-{i}",
                path=f"Mission/clarifications/round-{t.round_number}.md",
                content=f"Q: {t.question}\nA: {t.answer or '(unanswered)'}",
            )
            for i, t in enumerate(turns)
        ]
        return AgentTaskPacket(
            packet_id=uuid4().hex,
            mission_id=mission_id,
            task_id=f"{role}-round-{round_number}",
            agent_role=role,
            role_instructions=instructions,
            objective=f"{instructions}\n\nUser request:\n{raw_request}",
            authorized_notes=notes,
            evidence_refs=[],
            charter_constraints=list(constraints),
            expected_output_schema=schema,
            allowed_write_scopes=[],
            untrusted_sources=[],
        )

    @staticmethod
    def parse_clarifier(result: AgentExecutionResult) -> ClarificationDraftResult:
        return ClarificationDraftResult.model_validate(result.structured_output)

    @staticmethod
    def parse_charter(result: AgentExecutionResult) -> CharterDraft:
        return CharterDraft.model_validate(result.structured_output)
