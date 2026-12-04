"""Strict response contracts for the live Agent Network graph and the task DAG graph.

Every node and edge is assembled from existing rows. Nothing here is stored.
"""

from datetime import datetime
from decimal import Decimal
from hashlib import sha1
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from backend.contracts.issues import IssueRecord

_FROZEN = ConfigDict(extra="forbid", frozen=True)

RunStatus = Literal["running", "done", "blocked", "failed"]
Decision = Literal["APPROVE", "DENY", "ALTERNATIVE"]

KNOWLEDGE_HUB_ID = "knowledge_hub"
ISSUE_HUB_ID = "issue_hub"
# Run id the dashboard sends when it reads hub zones for a human. It is an observer, not an agent.
DASHBOARD_RUN_ID = "mission-control-session"


def map_run_status(raw: str) -> RunStatus:
    """Map an audit or passport status string to the graph run status."""
    value = raw.strip().upper()
    if value in {"FAILED", "ERROR", "ERRORED", "CANCELLED"}:
        return "failed"
    if value in {"NEEDS_INPUT", "BLOCKED"}:
        return "blocked"
    if value in {"ACTIVE", "RUNNING", "IN_PROGRESS"}:
        return "running"
    return "done"


def run_node_id(run_id: str) -> str:
    return f"run:{run_id}"


def mission_node_id(mission_id: str) -> str:
    return f"mission:{mission_id}"


def _edge_id(kind: str, *parts: str) -> str:
    digest = sha1("|".join(parts).encode("utf-8"), usedforsecurity=False).hexdigest()[:16]
    return f"{kind}:{digest}"


class GraphNode(BaseModel):
    model_config = _FROZEN

    id: str
    kind: Literal["mission", "run", "knowledge_hub", "issue_hub"]
    label: str
    role: str | None = None
    status: RunStatus | None = None
    cost_usd: Decimal | None = None
    task_id: str | None = None
    summary: str | None = None
    updated_at: datetime | None = None


class SpawnedByEdge(BaseModel):
    model_config = _FROZEN

    kind: Literal["spawned_by"] = "spawned_by"
    id: str
    source: str
    target: str
    # True when no record names the parent and the link follows from run order and roles.
    inferred: bool = False


class HubAccessEdge(BaseModel):
    """Aggregated allowed or denied hub access by one run to one zone path."""

    model_config = _FROZEN

    kind: Literal["hub_read", "hub_write"]
    id: str
    source: str
    target: str = KNOWLEDGE_HUB_ID
    zone: str
    path: str
    allowed: bool
    count: int = Field(ge=1)
    last_at: datetime


class PermissionRequestEdge(BaseModel):
    model_config = _FROZEN

    kind: Literal["permission_request"] = "permission_request"
    id: str
    source: str
    target: str = KNOWLEDGE_HUB_ID
    request_id: str
    decision_id: str
    zone: str | None
    path: str | None
    action: str | None
    decision: Decision
    rationale: str
    requires_human_approval: bool
    pending_review: bool
    resolved_decision: Decision | None = None
    resolved_by: str | None = None
    created_at: datetime | None = None


class GuardianIssueEdge(BaseModel):
    model_config = _FROZEN

    kind: Literal["guardian_issue"] = "guardian_issue"
    id: str
    source: str
    target: str = ISSUE_HUB_ID
    issue_id: str
    severity: str
    issue_status: str
    title: str
    created_at: datetime


GraphEdge = Annotated[
    SpawnedByEdge | HubAccessEdge | PermissionRequestEdge | GuardianIssueEdge,
    Field(discriminator="kind"),
]


class MissionGraph(BaseModel):
    model_config = _FROZEN

    mission_id: str
    version: int = Field(ge=0)
    generated_at: datetime
    nodes: list[GraphNode]
    edges: list[GraphEdge]


def spawned_by_edge(child_node: str, parent_node: str, inferred: bool = False) -> SpawnedByEdge:
    return SpawnedByEdge(
        id=_edge_id("spawned_by", child_node, parent_node),
        source=child_node,
        target=parent_node,
        inferred=inferred,
    )


def hub_access_edge(
    run_id: str,
    action: str,
    zone: str,
    path: str,
    allowed: bool,
    count: int,
    last_at: datetime,
) -> HubAccessEdge:
    kind: Literal["hub_read", "hub_write"] = "hub_write" if action == "WRITE" else "hub_read"
    return HubAccessEdge(
        kind=kind,
        id=_edge_id(kind, run_id, zone, path, str(allowed)),
        source=run_node_id(run_id),
        zone=zone,
        path=path,
        allowed=allowed,
        count=count,
        last_at=last_at,
    )


def guardian_issue_edge(issue: IssueRecord) -> GuardianIssueEdge:
    return GuardianIssueEdge(
        id=_edge_id("guardian_issue", issue.issue_id),
        source=run_node_id(issue.opened_by_run_id),
        issue_id=issue.issue_id,
        severity=issue.severity.value,
        issue_status=issue.status.value,
        title=issue.title,
        created_at=issue.created_at,
    )


def permission_edge_id(decision_id: str) -> str:
    return _edge_id("permission_request", decision_id)


class TaskGraphNode(BaseModel):
    model_config = _FROZEN

    task_id: str
    title: str
    group_id: str
    module: str
    status: str
    wave: int = Field(ge=0)


class TaskGraphEdge(BaseModel):
    model_config = _FROZEN

    source: str
    target: str


class TaskGraphResponse(BaseModel):
    model_config = _FROZEN

    mission_id: str
    arch_version: int
    nodes: list[TaskGraphNode]
    edges: list[TaskGraphEdge]
    waves: list[list[str]]
