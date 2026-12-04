"""Permission review and grant governance endpoints."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, ConfigDict, Field

from backend.api.common import Identity, MissionId, PrincipalDep, Session, require_role
from backend.api.missions import get_fresh_launcher
from backend.contracts.mission import NonBlank
from backend.contracts.permissions import (
    AccessCheckDecision,
    AgentRole,
    PermissionDecisionRecord,
    PermissionRequest,
    PermissionResolution,
)
from backend.knowledge_hub import CapabilityACLEngine, PermissionDeniedError
from backend.monitoring.events import publish_session_event
from backend.monitoring.network_graph import load_permission_edge, permission_edge_event
from backend.monitoring.run_recorder import RecordingLauncher
from backend.permissions import PermissionReviewService
from backend.permissions.human_resolution import PermissionResolutionService

router = APIRouter(prefix="/api/v1/permissions", tags=["permissions"])

Launcher = Annotated[RecordingLauncher, Depends(get_fresh_launcher)]


class ExpireGrantsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: NonBlank
    agent_run_id: str | None = None


class ResolveDecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: Literal["APPROVE", "DENY", "ALTERNATIVE"]
    rationale: str = Field(min_length=1, max_length=2000)
    alternative_summary_path: str | None = Field(default=None, max_length=512)


@router.post("/{mission_id}/requests", status_code=status.HTTP_201_CREATED)
async def submit_permission_request(
    mission_id: MissionId,
    body: PermissionRequest,
    identity: Identity,
    session: Session,
    launcher: Launcher,
) -> PermissionDecisionRecord:
    if (body.requesting_agent_id, body.requesting_run_id, body.requesting_role) != (
        identity.agent_id,
        identity.run_id,
        identity.role,
    ):
        raise PermissionDeniedError(
            AccessCheckDecision(
                allowed=False,
                matched_rule="identity_mismatch",
                denial_reason="a request may only be filed by the agent run it names",
            )
        )
    record = await PermissionReviewService(session, launcher).evaluate_request(mission_id, body)
    edge = await load_permission_edge(session, mission_id, record.decision_id)
    if edge is not None:
        await publish_session_event(
            session, mission_id, "graph.edge_added", permission_edge_event(edge)
        )
    return record


@router.get("/{mission_id}/decisions")
async def list_decisions(
    mission_id: MissionId, identity: Identity, session: Session, launcher: Launcher
) -> list[PermissionDecisionRecord]:
    require_role(identity, AgentRole.MASTER, AgentRole.MISSION_GUARDIAN)
    return await PermissionReviewService(session, launcher).list_decisions(mission_id)


@router.post("/{mission_id}/grants/expire")
async def expire_grants(
    mission_id: MissionId, body: ExpireGrantsBody, identity: Identity, session: Session
) -> dict[str, int]:
    require_role(identity, AgentRole.MASTER)
    count = await CapabilityACLEngine(session).expire_task_grants(
        mission_id, body.task_id, body.agent_run_id
    )
    return {"expired_count": count}


@router.post("/{mission_id}/decisions/{decision_id}/resolve")
async def resolve_decision(
    mission_id: MissionId,
    decision_id: str,
    body: ResolveDecisionBody,
    principal: PrincipalDep,
    session: Session,
) -> PermissionResolution:
    """A human owner or the Master settles a decision that did not approve access."""
    row = await PermissionResolutionService(session).resolve(
        mission_id,
        decision_id,
        body.outcome,
        body.rationale,
        body.alternative_summary_path,
        principal.actor,
        principal.kind,
    )
    resolution = PermissionResolution(
        decision_id=row.decision_id,
        request_id=row.request_id,
        outcome=body.outcome,
        rationale=row.rationale,
        alternative_summary_path=row.alternative_summary_path,
        issued_grant_id=row.issued_grant_id,
        resolved_by=row.resolved_by,
        resolved_kind=row.resolved_kind,
        created_at=row.created_at,
    )
    await session.commit()
    edge = await load_permission_edge(session, mission_id, decision_id)
    if edge is not None:
        await publish_session_event(
            session, mission_id, "graph.edge_added", permission_edge_event(edge)
        )
    return resolution
