"""Capability-enforced Central Knowledge Hub endpoints."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict

from backend.api.common import Identity, MissionId, Session, enforce_hub_access
from backend.contracts.mission import NonBlank
from backend.contracts.permissions import AccessAction, HubZone
from backend.knowledge_hub import (
    AgentCompletionLog,
    AgentLogService,
    CrossAgentRequestQueue,
    HubArtifactRecord,
    HubArtifactWrite,
    KnowledgeHubRepository,
    ResearchRequestCreate,
    ResearchRequestRecord,
    SharedWatchlistService,
    SummaryNoteRecord,
    SummaryNoteService,
    SummaryNoteWrite,
    WatchlistEntry,
    WatchlistEntryCreate,
)

router = APIRouter(prefix="/api/v1/hub", tags=["hub"])

R = AccessAction.READ
W = AccessAction.WRITE


class ClaimRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_task_id: NonBlank


def _scope(prefix: str | None, identity_branch: str | None) -> str:
    scope = prefix or identity_branch
    if scope is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "branch_prefix or the X-Assigned-Branch header is required",
        )
    return scope


@router.post("/{mission_id}/artifacts", status_code=status.HTTP_201_CREATED)
async def write_artifact(
    mission_id: MissionId,
    body: HubArtifactWrite,
    zone: HubZone,
    branch_path: str,
    identity: Identity,
    session: Session,
) -> HubArtifactRecord:
    await enforce_hub_access(session, mission_id, identity, W, zone, branch_path)
    return await KnowledgeHubRepository(session).write_artifact(
        mission_id, zone.value, branch_path, body, identity.agent_id, identity.role.value
    )


@router.get("/{mission_id}/artifacts")
async def read_artifacts(
    mission_id: MissionId,
    zone: HubZone,
    identity: Identity,
    session: Session,
    branch_path: str | None = None,
    branch_prefix: str | None = None,
    version: Annotated[int | None, Query(ge=1)] = None,
) -> HubArtifactRecord | list[HubArtifactRecord]:
    repo = KnowledgeHubRepository(session)
    if branch_path is not None:
        await enforce_hub_access(session, mission_id, identity, R, zone, branch_path)
        found = await repo.read_artifact(mission_id, zone.value, branch_path, version)
        if found is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "artifact not found")
        return found
    prefix = _scope(branch_prefix, identity.assigned_branch)
    await enforce_hub_access(session, mission_id, identity, R, zone, prefix)
    return await repo.list_zone_artifacts(mission_id, zone.value, prefix)


@router.post("/{mission_id}/summaries", status_code=status.HTTP_201_CREATED)
async def upsert_summary(
    mission_id: MissionId,
    body: SummaryNoteWrite,
    branch_path: str,
    identity: Identity,
    session: Session,
) -> SummaryNoteRecord:
    await enforce_hub_access(session, mission_id, identity, W, HubZone.SUMMARY_NOTES, branch_path)
    return await SummaryNoteService(session).upsert_summary(
        mission_id, branch_path, body, identity.agent_id
    )


@router.get("/{mission_id}/summaries")
async def get_summaries(
    mission_id: MissionId,
    identity: Identity,
    session: Session,
    branch_prefix: str | None = None,
) -> list[SummaryNoteRecord]:
    prefix = _scope(branch_prefix, identity.assigned_branch)
    await enforce_hub_access(session, mission_id, identity, R, HubZone.SUMMARY_NOTES, prefix)
    return await SummaryNoteService(session).get_summaries(mission_id, prefix)


@router.post("/{mission_id}/watchlist", status_code=status.HTTP_201_CREATED)
async def submit_watchlist_entry(
    mission_id: MissionId, body: WatchlistEntryCreate, identity: Identity, session: Session
) -> WatchlistEntry:
    await enforce_hub_access(
        session, mission_id, identity, W, HubZone.SHARED_WATCHLIST, "watchlist"
    )
    return await SharedWatchlistService(session).submit_entry(mission_id, body, identity.agent_id)


@router.get("/{mission_id}/watchlist")
async def list_watchlist(
    mission_id: MissionId, identity: Identity, session: Session, domain_tag: str | None = None
) -> list[WatchlistEntry]:
    await enforce_hub_access(
        session, mission_id, identity, R, HubZone.SHARED_WATCHLIST, "watchlist"
    )
    return await SharedWatchlistService(session).list_active_entries(mission_id, domain_tag)


@router.post("/{mission_id}/requests", status_code=status.HTTP_201_CREATED)
async def enqueue_request(
    mission_id: MissionId, body: ResearchRequestCreate, identity: Identity, session: Session
) -> ResearchRequestRecord:
    await enforce_hub_access(
        session, mission_id, identity, W, HubZone.CROSS_AGENT_REQUESTS, "requests"
    )
    return await CrossAgentRequestQueue(session).enqueue_request(
        mission_id, body, identity.agent_id
    )


@router.post("/{mission_id}/requests/{request_id}/claim")
async def claim_request(
    mission_id: MissionId,
    request_id: str,
    body: ClaimRequestBody,
    identity: Identity,
    session: Session,
) -> ResearchRequestRecord:
    await enforce_hub_access(
        session, mission_id, identity, W, HubZone.CROSS_AGENT_REQUESTS, "requests"
    )
    return await CrossAgentRequestQueue(session).claim_request(
        mission_id, request_id, identity.agent_id, body.target_task_id
    )


@router.get("/{mission_id}/requests")
async def list_requests(
    mission_id: MissionId,
    identity: Identity,
    session: Session,
    suggested_destination_prefix: str | None = None,
) -> list[ResearchRequestRecord]:
    await enforce_hub_access(
        session, mission_id, identity, R, HubZone.CROSS_AGENT_REQUESTS, "requests"
    )
    return await CrossAgentRequestQueue(session).list_open_requests(
        mission_id, suggested_destination_prefix
    )


@router.post("/{mission_id}/logs", status_code=status.HTTP_201_CREATED)
async def append_log(
    mission_id: MissionId, body: AgentCompletionLog, identity: Identity, session: Session
) -> AgentCompletionLog:
    await enforce_hub_access(session, mission_id, identity, W, HubZone.AGENT_LOGS, "logs")
    if body.mission_id != mission_id or body.agent_id != identity.agent_id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "log mission_id and agent_id must match the caller"
        )
    return await AgentLogService(session).append_completion_log(body)


@router.get("/{mission_id}/logs")
async def list_logs(
    mission_id: MissionId, identity: Identity, session: Session, task_id: str | None = None
) -> list[AgentCompletionLog]:
    await enforce_hub_access(session, mission_id, identity, R, HubZone.AGENT_LOGS, "logs")
    return await AgentLogService(session).list_logs(mission_id, task_id)
