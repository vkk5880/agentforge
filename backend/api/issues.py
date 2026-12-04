"""Central Issue Hub endpoints: open, triage, transition, verify and stage gates."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, ConfigDict, Field

from backend.api.common import Identity, MissionId, Session, require_role
from backend.api.missions import get_fresh_launcher
from backend.contracts.graph import guardian_issue_edge
from backend.contracts.issues import (
    IssueCreate,
    IssueRecord,
    IssueRouteDecision,
    IssueSeverity,
    IssueStatus,
    IssueTransitionRequest,
)
from backend.contracts.permissions import AgentRole
from backend.issue_hub import (
    IssueHubRepository,
    IssueVerificationResult,
    MasterStageIssueGate,
    SpecialistIssueRouter,
    StageGateEvaluation,
)
from backend.monitoring.events import publish_session_event
from backend.monitoring.run_recorder import RecordingLauncher

router = APIRouter(prefix="/api/v1/issues", tags=["issues"])

Launcher = Annotated[RecordingLauncher, Depends(get_fresh_launcher)]


class TriageBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    severity: IssueSeverity
    target_override: str | None = None


class TransitionBody(BaseModel):
    """Actor identity comes from the X-Agent-* headers, never from the body."""

    model_config = ConfigDict(extra="forbid")

    to_status: IssueStatus
    note: str = Field(default="", max_length=4000)
    fix_artifact_refs: list[str] = Field(default_factory=list, max_length=50)
    waiver_reason: str | None = None
    user_approved: bool = False
    deferred_to_stage: str | None = None


@router.post("/{mission_id}", status_code=status.HTTP_201_CREATED)
async def open_issue(
    mission_id: MissionId, body: IssueCreate, identity: Identity, session: Session
) -> IssueRecord:
    record = await IssueHubRepository(session).open_issue(
        mission_id, body, identity.agent_id, identity.run_id, identity.role.value
    )
    if identity.role is AgentRole.MISSION_GUARDIAN:
        await publish_session_event(
            session,
            mission_id,
            "graph.edge_added",
            guardian_issue_edge(record).model_dump(mode="json"),
        )
    return record


@router.get("/{mission_id}")
async def list_issues(
    mission_id: MissionId,
    identity: Identity,
    session: Session,
    status_filter: Annotated[list[IssueStatus] | None, Query(alias="status")] = None,
    severity: IssueSeverity | None = None,
    stage_gate: str | None = None,
) -> list[IssueRecord]:
    return await IssueHubRepository(session).list_issues(
        mission_id, status_filter, severity, stage_gate
    )


@router.post("/{mission_id}/gates/{target_stage}")
async def enforce_gate(
    mission_id: MissionId,
    target_stage: str,
    identity: Identity,
    session: Session,
    launcher: Launcher,
) -> StageGateEvaluation:
    require_role(identity, AgentRole.MASTER)
    return await MasterStageIssueGate(session, launcher).enforce_stage_gate(
        mission_id, target_stage, identity.run_id
    )


@router.post("/{mission_id}/{issue_id}/triage")
async def triage_issue(
    mission_id: MissionId,
    issue_id: str,
    body: TriageBody,
    identity: Identity,
    session: Session,
) -> IssueRouteDecision:
    return await SpecialistIssueRouter(session).triage_and_route(
        mission_id,
        issue_id,
        identity.run_id,
        body.severity,
        body.target_override,
        actor_role=identity.role.value,
        master_agent_id=identity.agent_id,
    )


@router.post("/{mission_id}/{issue_id}/transition")
async def transition_issue(
    mission_id: MissionId,
    issue_id: str,
    body: TransitionBody,
    identity: Identity,
    session: Session,
) -> IssueRecord:
    request = IssueTransitionRequest(
        to_status=body.to_status,
        actor_agent_id=identity.agent_id,
        actor_run_id=identity.run_id,
        actor_role=identity.role.value,
        note=body.note,
        fix_artifact_refs=body.fix_artifact_refs,
        waiver_reason=body.waiver_reason,
        user_approved=body.user_approved,
        deferred_to_stage=body.deferred_to_stage,
    )
    return await IssueHubRepository(session).transition_issue(mission_id, issue_id, request)


@router.post("/{mission_id}/{issue_id}/verify")
async def verify_issue(
    mission_id: MissionId,
    issue_id: str,
    identity: Identity,
    session: Session,
    launcher: Launcher,
) -> IssueVerificationResult:
    require_role(identity, AgentRole.MASTER)
    return await MasterStageIssueGate(session, launcher).verify_fixed_issue(mission_id, issue_id)
