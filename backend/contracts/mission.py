"""Mission lifecycle contracts."""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]

_STRICT = ConfigDict(extra="forbid", strict=True)
_FROZEN = ConfigDict(extra="forbid", strict=True, frozen=True)


class MissionStage(StrEnum):
    DRAFT = "DRAFT"
    CLARIFYING = "CLARIFYING"
    AWAITING_CHARTER_APPROVAL = "AWAITING_CHARTER_APPROVAL"
    CHARTER_APPROVED = "CHARTER_APPROVED"
    BROAD_RESEARCH = "BROAD_RESEARCH"
    ARCHITECTURE = "ARCHITECTURE"
    PLANNING = "PLANNING"
    EXECUTION = "EXECUTION"
    VERIFICATION = "VERIFICATION"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


_NEEDS_CONTENT = frozenset(
    {
        MissionStage.AWAITING_CHARTER_APPROVAL,
        MissionStage.CHARTER_APPROVED,
        MissionStage.BROAD_RESEARCH,
        MissionStage.ARCHITECTURE,
        MissionStage.PLANNING,
        MissionStage.EXECUTION,
        MissionStage.VERIFICATION,
        MissionStage.COMPLETED,
    }
)
_NEEDS_APPROVAL = _NEEDS_CONTENT - {MissionStage.AWAITING_CHARTER_APPROVAL}


class ClarificationQuestion(BaseModel):
    model_config = _FROZEN

    question_id: NonBlank
    question: NonBlank
    rationale: str = ""


class ClarificationAnswer(BaseModel):
    model_config = _FROZEN

    question_id: NonBlank
    answer: NonBlank


class MissionCharter(BaseModel):
    model_config = _FROZEN

    mission_id: NonBlank
    version: Annotated[int, Field(ge=1)]
    title: NonBlank
    raw_request: NonBlank
    objective: NonBlank
    requirements: list[NonBlank]
    constraints: list[NonBlank]
    acceptance_criteria: list[NonBlank]
    stage: MissionStage
    approved_at: datetime | None = None
    approved_by: NonBlank | None = None

    @model_validator(mode="after")
    def _check_invariants(self) -> Self:
        if self.stage in _NEEDS_CONTENT and not (self.requirements and self.acceptance_criteria):
            raise ValueError("requirements and acceptance_criteria must be non-empty")
        if self.stage in _NEEDS_APPROVAL and (self.approved_at is None or self.approved_by is None):
            raise ValueError("approved charter requires approved_at and approved_by")
        return self


class MissionCreateRequest(BaseModel):
    model_config = _STRICT

    title: NonBlank
    raw_request: NonBlank
    constraints: list[NonBlank] = Field(default_factory=list)


class MissionRecordResponse(BaseModel):
    model_config = _FROZEN

    mission_id: str
    title: str
    raw_request: str
    constraints: list[str]
    stage: MissionStage
    clarification_round: int
    pending_questions: list[ClarificationQuestion]
    charter: MissionCharter | None
    created_at: datetime
    updated_at: datetime
