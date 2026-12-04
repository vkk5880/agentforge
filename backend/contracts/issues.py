"""Universal Central Issue Hub contracts: a 10-state lifecycle open to every agent role."""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from backend.contracts.mission import NonBlank

_FROZEN = ConfigDict(extra="forbid", frozen=True)


class IssueStatus(StrEnum):
    OPEN = "OPEN"
    TRIAGED = "TRIAGED"
    ASSIGNED = "ASSIGNED"
    IN_PROGRESS = "IN_PROGRESS"
    BLOCKED = "BLOCKED"
    FIXED = "FIXED"
    VERIFYING = "VERIFYING"
    RESOLVED = "RESOLVED"
    REOPENED = "REOPENED"
    WAIVED = "WAIVED"


class IssueSeverity(StrEnum):
    MANDATORY = "MANDATORY"
    OPTIONAL = "OPTIONAL"
    INFORMATIONAL = "INFORMATIONAL"


class IssueType(StrEnum):
    RESEARCH_GAP = "RESEARCH_GAP"
    UNSUPPORTED_CLAIM = "UNSUPPORTED_CLAIM"
    BETTER_ALTERNATIVE = "BETTER_ALTERNATIVE"
    MISSING_DEPENDENCY = "MISSING_DEPENDENCY"
    IMPLEMENTATION_DEFECT = "IMPLEMENTATION_DEFECT"
    SECURITY_VULNERABILITY = "SECURITY_VULNERABILITY"
    MISSION_DRIFT = "MISSION_DRIFT"
    ARCHITECTURE_CHANGE = "ARCHITECTURE_CHANGE"
    PLAN_DECOMPOSITION = "PLAN_DECOMPOSITION"
    PERMISSION_ESCALATION = "PERMISSION_ESCALATION"
    TEST_CHANGE = "TEST_CHANGE"
    PLANNING_ESCALATION = "PLANNING_ESCALATION"
    SCHEDULING_ESCALATION = "SCHEDULING_ESCALATION"


class IssueCreate(BaseModel):
    model_config = _FROZEN

    issue_type: IssueType
    severity: IssueSeverity = IssueSeverity.MANDATORY
    title: NonBlank = Field(max_length=255)
    description: NonBlank = Field(max_length=8000)
    evidence_refs: list[str] = Field(default_factory=list, max_length=50)
    affected_task_id: str | None = None
    recommended_action: str = Field(default="", max_length=2000)
    stage_gate: str | None = None


class IssueRecord(BaseModel):
    model_config = _FROZEN

    issue_id: str
    mission_id: str
    status: IssueStatus
    severity: IssueSeverity
    issue_type: IssueType
    title: str
    description: str
    evidence_refs: list[str]
    affected_task_id: str | None
    recommended_action: str
    stage_gate: str | None
    opened_by_agent_id: str
    opened_by_run_id: str
    opened_by_role: str
    assigned_role: str | None = None
    fixed_by_agent_id: str | None = None
    fixed_by_run_id: str | None = None
    fix_artifact_refs: list[str] = Field(default_factory=list)
    verified_by_agent_id: str | None = None
    verified_by_run_id: str | None = None
    waiver_reason: str | None = None
    user_approved: bool = False
    deferred_to_stage: str | None = None
    created_at: datetime
    updated_at: datetime


class IssueTransitionRequest(BaseModel):
    model_config = _FROZEN

    to_status: IssueStatus
    actor_agent_id: NonBlank
    actor_run_id: NonBlank
    actor_role: NonBlank
    note: str = Field(default="", max_length=4000)
    severity: IssueSeverity | None = None
    assigned_role: str | None = None
    fix_artifact_refs: list[str] = Field(default_factory=list, max_length=50)
    waiver_reason: str | None = None
    user_approved: bool = False
    deferred_to_stage: str | None = None


class IssueTransitionEntry(BaseModel):
    model_config = _FROZEN

    issue_id: str
    from_status: IssueStatus
    to_status: IssueStatus
    actor_agent_id: str
    actor_run_id: str
    actor_role: str
    note: str
    user_approved: bool
    created_at: datetime


class IssueRouteDecision(BaseModel):
    model_config = _FROZEN

    issue_id: str
    target_specialist_role: str
    assigned_severity: IssueSeverity
    new_status: IssueStatus
