"""Permission review and grant governance endpoints."""

from typing import Annotated

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, ConfigDict

from backend.agent_runtime import FreshAgentLauncher
from backend.api.common import Identity, MissionId, Session, require_role
from backend.api.missions import get_fresh_launcher
from backend.contracts.mission import NonBlank
from backend.contracts.permissions import (
    AccessCheckDecision,
    AgentRole,
    PermissionDecisionRecord,
    PermissionRequest,
)
from backend.knowledge_hub import CapabilityACLEngine, PermissionDeniedError
from backend.permissions import PermissionReviewService

router = APIRouter(prefix="/api/v1/permissions", tags=["permissions"])

Launcher = Annotated[FreshAgentLauncher, Depends(get_fresh_launcher)]


class ExpireGrantsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: NonBlank
    agent_run_id: str | None = None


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
    return await PermissionReviewService(session, launcher).evaluate_request(mission_id, body)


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
