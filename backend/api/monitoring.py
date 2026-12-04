"""Passport, replay, guardian and workforce endpoints for the Mission Control dashboard."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from backend.api.common import MissionId, Session
from backend.api.missions import get_fresh_launcher, get_settings_dep
from backend.api.stream import Broadcaster
from backend.config import Settings
from backend.contracts.issues import IssueRecord
from backend.contracts.mission import NonBlank
from backend.db.models import AgentRunAuditRow
from backend.mission_engine.controller import AgentLauncherProtocol
from backend.monitoring import (
    AgentPassport,
    CostTracker,
    GuardianAlert,
    GuardianCheckResult,
    MissionCostSummary,
    MissionGuardianMonitor,
    PassportService,
    ReplayEngine,
    ReplayFixtureNotFoundError,
    ReplaySessionResult,
)
from backend.monitoring.cost_tracker import ModelRateCard
from backend.orchestration.backend_scheduler import ExecutionScheduleRow
from backend.orchestration.worker_allocator import WorktreeLeaseRow

router = APIRouter(prefix="/api/v1/missions", tags=["monitoring"])
monitoring_router = router

AppSettings = Annotated[Settings, Depends(get_settings_dep)]
Launcher = Annotated[AgentLauncherProtocol, Depends(get_fresh_launcher)]


class ReplayBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fixture_id: NonBlank


class GuardianStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mission_id: str
    authority: str
    alerts: list[GuardianAlert]
    guardian_issues: list[IssueRecord]
    cost: MissionCostSummary


class WorkforceNode(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    session_id: str
    agent_role: str
    task_id: str
    status: str
    summary: str
    spawn_flags: dict[str, Any]
    session_terminated: bool
    created_at: str


class WorktreeView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    lease_id: str
    task_id: str
    worktree_path: str
    branch_name: str
    status: str


class ExecutionView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mission_id: str
    schedule_id: str | None
    c_max: int | None
    active_workers: int
    waves: list[dict[str, Any]]
    worktrees: list[WorktreeView]


@router.get("/{mission_id}/passports")
async def list_passports(
    mission_id: MissionId, session: Session, settings: AppSettings
) -> list[AgentPassport]:
    return await PassportService(session, _rate_card(settings)).list_passports(mission_id)


@router.post("/{mission_id}/replay")
async def replay(
    mission_id: MissionId,
    body: ReplayBody,
    session: Session,
    settings: AppSettings,
    broadcaster: Broadcaster,
) -> ReplaySessionResult:
    path = settings.replay_fixture_path
    if path is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "no replay fixture store is configured")
    try:
        return await ReplayEngine(session, broadcaster).replay_mission(body.fixture_id, path)
    except ReplayFixtureNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc


@router.get("/{mission_id}/guardian")
async def guardian_status(
    mission_id: MissionId, session: Session, launcher: Launcher, settings: AppSettings
) -> GuardianStatus:
    monitor = MissionGuardianMonitor(session, launcher)
    issues = [
        i
        for i in await monitor.hub.list_issues(mission_id)
        if i.opened_by_role == "MISSION_GUARDIAN"
    ]
    return GuardianStatus(
        mission_id=mission_id,
        authority="MONITOR-ONLY (NO WRITE ACCESS)",
        alerts=await monitor.evaluate_deterministic(mission_id),
        guardian_issues=issues,
        cost=await CostTracker(session).summarize(mission_id, settings.budget_ceiling_usd),
    )


@router.post("/{mission_id}/guardian/audit")
async def guardian_audit(
    mission_id: MissionId, session: Session, launcher: Launcher, broadcaster: Broadcaster
) -> GuardianCheckResult:
    monitor = MissionGuardianMonitor(session, launcher, broadcaster)
    alerts = await monitor.evaluate_deterministic(mission_id)
    if not alerts:
        raise HTTPException(status.HTTP_409_CONFLICT, "no deterministic alerts to audit")
    return await monitor.run_fresh_ai_audit(mission_id, alerts)


@router.get("/{mission_id}/workforce")
async def workforce(mission_id: MissionId, session: Session) -> list[WorkforceNode]:
    rows = await session.scalars(
        select(AgentRunAuditRow)
        .where(AgentRunAuditRow.mission_id == mission_id)
        .order_by(AgentRunAuditRow.created_at, AgentRunAuditRow.run_id)
    )
    return [
        WorkforceNode(
            run_id=r.run_id,
            session_id=r.session_id,
            agent_role=r.agent_role,
            task_id=r.task_id,
            status=r.status,
            summary=r.summary,
            spawn_flags=dict(r.spawn_flags_json),
            session_terminated=r.session_terminated,
            created_at=r.created_at.isoformat(),
        )
        for r in rows
    ]


@router.get("/{mission_id}/execution")
async def execution(mission_id: MissionId, session: Session) -> ExecutionView:
    schedule = await session.scalar(
        select(ExecutionScheduleRow)
        .where(ExecutionScheduleRow.mission_id == mission_id)
        .order_by(ExecutionScheduleRow.created_at.desc(), ExecutionScheduleRow.schedule_id)
        .limit(1)
    )
    leases = await session.scalars(
        select(WorktreeLeaseRow)
        .where(WorktreeLeaseRow.mission_id == mission_id)
        .order_by(WorktreeLeaseRow.created_at, WorktreeLeaseRow.lease_id)
    )
    views = [
        WorktreeView(
            lease_id=r.lease_id,
            task_id=r.task_id,
            worktree_path=r.worktree_path,
            branch_name=r.branch_name,
            status=r.status,
        )
        for r in leases
    ]
    return ExecutionView(
        mission_id=mission_id,
        schedule_id=schedule.schedule_id if schedule else None,
        c_max=schedule.c_max if schedule else None,
        active_workers=sum(1 for v in views if v.status == "ACTIVE"),
        waves=list(schedule.schedule_json.get("waves", [])) if schedule else [],
        worktrees=views,
    )


def _rate_card(settings: Settings) -> ModelRateCard:
    return ModelRateCard(
        prompt_usd_per_1k=settings.prompt_usd_per_1k,
        completion_usd_per_1k=settings.completion_usd_per_1k,
    )
