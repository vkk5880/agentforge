"""Capability, access-check and permission-review contracts for the Central Knowledge Hub."""

import re
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.contracts.mission import NonBlank

_FROZEN = ConfigDict(extra="forbid", frozen=True)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_SECRET_SEGMENT = re.compile(
    r"(^\.env|secret|credential|passw(or)?d|private[_-]?key|id_rsa|\.pem$|\.key$)", re.IGNORECASE
)
_PROTECTED_ROOTS = (("tests", "baseline"),)


class HubZone(StrEnum):
    MISSION_CHARTER = "MISSION_CHARTER"
    RESEARCH_LIBRARY = "RESEARCH_LIBRARY"
    SUMMARY_NOTES = "SUMMARY_NOTES"
    SHARED_WATCHLIST = "SHARED_WATCHLIST"
    CROSS_AGENT_REQUESTS = "CROSS_AGENT_REQUESTS"
    AGENT_LOGS = "AGENT_LOGS"
    ACCESS_CONTROL_DECISIONS = "ACCESS_CONTROL_DECISIONS"


class AgentRole(StrEnum):
    MASTER = "MASTER"
    SUBMASTER = "SUBMASTER"
    RESEARCH_WORKER = "RESEARCH_WORKER"
    VERIFIER = "VERIFIER"
    CHALLENGER = "CHALLENGER"
    IMPLEMENTATION_WORKER = "IMPLEMENTATION_WORKER"
    QA_SECURITY = "QA_SECURITY"
    MISSION_GUARDIAN = "MISSION_GUARDIAN"


class AccessAction(StrEnum):
    READ = "READ"
    WRITE = "WRITE"


class PermissionOutcome(StrEnum):
    APPROVE = "APPROVE"
    DENY = "DENY"
    ALTERNATIVE = "ALTERNATIVE"


def normalize_branch_path(value: str) -> str:
    """Canonical hub path: no edge or repeated slashes; rejects traversal and control bytes."""
    if _CONTROL.search(value) or "\\" in value:
        raise ValueError("path contains control characters or backslashes")
    segments = [s.strip() for s in value.split("/") if s.strip()]
    if not segments:
        raise ValueError("path must not be empty")
    if any(s in {".", ".."} for s in segments):
        raise ValueError(f"path has traversal segments: {value!r}")
    return "/".join(segments)


def protected_path_reason(path: str) -> str | None:
    """Why a normalized path can never be granted to anyone, or None when it may be."""
    segments = path.split("/")
    lowered = [s.lower() for s in segments]
    for root in _PROTECTED_ROOTS:
        if any(lowered[i : i + len(root)] == list(root) for i in range(len(lowered))):
            return "protected baseline paths cannot be granted"
    if any(_SECRET_SEGMENT.search(s) for s in segments):
        return "secrets and credentials cannot be granted"
    return None


def path_within(path: str, prefix: str) -> bool:
    """Segment-exact containment: 'a/b' is within 'a/b' and 'a', never within 'a/bc'."""
    return path == prefix or path.startswith(prefix + "/")


class CapabilityGrantCreate(BaseModel):
    model_config = _FROZEN

    mission_id: NonBlank
    agent_id: NonBlank
    agent_run_id: NonBlank
    task_id: NonBlank
    read_prefixes: list[str] = Field(default_factory=list)
    write_prefixes: list[str] = Field(default_factory=list)
    expires_after_task: bool = True

    @field_validator("read_prefixes", "write_prefixes")
    @classmethod
    def _normalized(cls, value: list[str]) -> list[str]:
        return [normalize_branch_path(v) for v in value]


class CapabilityGrant(BaseModel):
    model_config = _FROZEN

    grant_id: str
    mission_id: str
    agent_id: str
    agent_run_id: str
    task_id: str
    read_prefixes: list[str]
    write_prefixes: list[str]
    expires_after_task: bool
    revoked: bool
    issued_by: str
    created_at: datetime


class AccessCheckRequest(BaseModel):
    model_config = _FROZEN

    mission_id: NonBlank
    agent_id: NonBlank
    agent_run_id: NonBlank
    role: AgentRole
    action: AccessAction
    zone: HubZone
    branch_path: str
    assigned_branch: str | None = None
    task_id: str | None = None


class AccessCheckDecision(BaseModel):
    model_config = _FROZEN

    allowed: bool
    matched_rule: str
    grant_id: str | None = None
    denial_reason: str | None = None


class PermissionRequest(BaseModel):
    """An out-of-scope access request. `reason` is untrusted text written by the requester."""

    model_config = _FROZEN

    request_id: NonBlank
    mission_id: str | None = None
    requesting_agent_id: NonBlank
    requesting_run_id: NonBlank
    requesting_role: AgentRole
    task_id: NonBlank
    zone: HubZone
    requested_path: str
    action: AccessAction = AccessAction.READ
    reason: str = Field(max_length=2000)


class PermissionDecisionRecord(BaseModel):
    model_config = _FROZEN

    decision_id: str
    request_id: str
    outcome: Literal["APPROVE", "DENY", "ALTERNATIVE"]
    rationale: str
    alternative_summary_path: str | None = None
    issued_grant_id: str | None = None
    requires_human_approval: bool = False
    session_run_id: str
    approved_read_prefixes: list[str] = Field(default_factory=list)
    approved_write_prefixes: list[str] = Field(default_factory=list)
    created_at: datetime | None = None


class PermissionResolution(BaseModel):
    """A human or Master settlement of a decision that did not approve access."""

    model_config = _FROZEN

    decision_id: str
    request_id: str
    outcome: Literal["APPROVE", "DENY", "ALTERNATIVE"]
    rationale: str
    alternative_summary_path: str | None = None
    issued_grant_id: str | None = None
    resolved_by: str
    resolved_kind: str
    created_at: datetime
