"""Architecture, task, schedule and QA endpoints. A thin typed adapter over the M4 services."""

from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.common import MissionId
from backend.api.missions import get_fresh_launcher, get_settings_dep
from backend.architect import (
    ArchitectAuthorityService,
    ArchitectureChangeController,
    ArchitectureChangeDecision,
    ArchitectureChangeRequest,
    ArchitectureReviewFailedError,
)
from backend.config import Settings
from backend.contracts.architecture import (
    ArchitectureAlreadyLockedError,
    ArchitectureLockRecord,
    ArchitectureNotLockedError,
    StaleArchitectureVersionError,
)
from backend.contracts.mission import NonBlank
from backend.contracts.permissions import (
    AccessAction,
    AccessCheckRequest,
    AgentRole,
    HubZone,
)
from backend.db import get_db_session
from backend.db.models import MissionTaskRow
from backend.knowledge_hub import CapabilityACLEngine
from backend.orchestration import (
    AdaptiveSchedulerCoordinator,
    ApprovedExecutionSchedule,
    CapacityEnvelope,
    CriticalPathMetrics,
    ImplementationTaskNode,
    SchedulingEscalationError,
    SplitVerificationVerdict,
    TaskDependencyGraph,
    VerifiedTaskDAG,
)
from backend.orchestration.dependency_graph import TaskStatus
from backend.orchestration.task_splitter import load_latest_dag_tasks
from backend.orchestration.worker_allocator import load_worker_results
from backend.verification import (
    BaselineManifestStore,
    BaselineTamperError,
    HierarchicalQAEngine,
    MissionQAPyramidSummary,
)

router = APIRouter(prefix="/api/v1/missions", tags=["architecture-and-execution"])

STALE_OR_UNLOCKED = "ARCHITECTURE_STALE_OR_UNLOCKED"
BASELINE_TAMPER = "BASELINE_TAMPER_DETECTED"
_DONE = frozenset({"COMPLETED", "MERGED"})

DbSession = Annotated[AsyncSession, Depends(get_db_session)]
Launcher = Annotated[Any, Depends(get_fresh_launcher)]
AppSettings = Annotated[Settings, Depends(get_settings_dep)]


class ArchitectureLockRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    charter_id: NonBlank
    research_package_id: NonBlank
    approved_by_master_run_id: NonBlank


class ArchitectureChangeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    issue_id: NonBlank
    request: ArchitectureChangeRequest
    master_triage_run_id: NonBlank


class MissionTasksResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mission_id: str
    arch_version: int
    dag_metrics: CriticalPathMetrics
    tasks: list[ImplementationTaskNode]


def _authority(session: AsyncSession, launcher: Any) -> ArchitectAuthorityService:
    return ArchitectAuthorityService(session, launcher)


def register_task_error_handlers(app: FastAPI) -> None:
    async def stale_or_unlocked(_: Request, __: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT, content={"detail": STALE_OR_UNLOCKED}
        )

    async def tamper(_: Request, __: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT, content={"detail": BASELINE_TAMPER}
        )

    async def already_locked(_: Request, __: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT, content={"detail": "ARCHITECTURE_ALREADY_LOCKED"}
        )

    app.add_exception_handler(ArchitectureNotLockedError, stale_or_unlocked)
    app.add_exception_handler(StaleArchitectureVersionError, stale_or_unlocked)
    app.add_exception_handler(BaselineTamperError, tamper)
    app.add_exception_handler(ArchitectureAlreadyLockedError, already_locked)


@router.get("/{mission_id}/architecture")
async def get_architecture(
    mission_id: MissionId, session: DbSession, launcher: Launcher
) -> ArchitectureLockRecord:
    try:
        return await _authority(session, launcher).get_active_lock(mission_id)
    except ArchitectureNotLockedError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "ARCHITECTURE_NOT_LOCKED") from exc


@router.post("/{mission_id}/architecture/lock", response_model=ArchitectureLockRecord)
async def lock_architecture(
    mission_id: MissionId, body: ArchitectureLockRequest, session: DbSession, launcher: Launcher
) -> ArchitectureLockRecord | JSONResponse:
    try:
        return await _authority(session, launcher).create_and_lock_initial_architecture(
            mission_id, body.charter_id, body.research_package_id, body.approved_by_master_run_id
        )
    except ArchitectureReviewFailedError as exc:
        await session.commit()  # keep the defect issue the failed review opened
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "detail": "ARCHITECTURE_REVIEW_FAILED",
                "issue_id": exc.issue_id,
                "defects": exc.defects,
            },
        )


@router.post("/{mission_id}/architecture/changes")
async def change_architecture(
    mission_id: MissionId, body: ArchitectureChangeBody, session: DbSession, launcher: Launcher
) -> ArchitectureChangeDecision:
    controller = ArchitectureChangeController(session, launcher)
    return await controller.evaluate_change_issue(
        mission_id, body.issue_id, body.request, body.master_triage_run_id
    )


@router.get("/{mission_id}/tasks")
async def list_tasks(
    mission_id: MissionId,
    session: DbSession,
    task_status: Annotated[TaskStatus | None, Query(alias="status")] = None,
    group: str | None = None,
) -> MissionTasksResponse:
    tasks = await load_latest_dag_tasks(session, mission_id)
    if not tasks:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "NO_TASKS")
    metrics = TaskDependencyGraph.validate_and_compute_metrics(tasks)
    shown = [
        t
        for t in tasks
        if (task_status is None or t.status == task_status)
        and (group is None or t.group_id == group)
    ]
    return MissionTasksResponse(
        mission_id=mission_id,
        arch_version=tasks[0].arch_version,
        dag_metrics=metrics,
        tasks=shown,
    )


@router.post("/{mission_id}/schedule", response_model=ApprovedExecutionSchedule)
async def schedule(
    mission_id: MissionId,
    envelope: CapacityEnvelope,
    session: DbSession,
    launcher: Launcher,
    settings: AppSettings,
) -> ApprovedExecutionSchedule | JSONResponse:
    await _authority(session, launcher).get_active_lock(mission_id)
    tasks = await load_latest_dag_tasks(session, mission_id)
    if not tasks:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "NO_TASKS")
    dag = VerifiedTaskDAG(
        dag_id=f"{mission_id}-current",
        mission_id=mission_id,
        arch_version=tasks[0].arch_version,
        groups=sorted({t.group_id for t in tasks}),
        tasks=tasks,
        metrics=TaskDependencyGraph.validate_and_compute_metrics(tasks),
        verifier_verdict=SplitVerificationVerdict(passed=True, defects=[]),
    )
    completed = {t.task_id for t in tasks if t.status in _DONE}
    grants = await _granted_capabilities(session, mission_id, tasks)
    try:
        approved = await AdaptiveSchedulerCoordinator(session, launcher).build_approved_schedule(
            dag, completed, envelope, grants
        )
    except SchedulingEscalationError as exc:
        await session.commit()  # keep the SCHEDULING_ESCALATION issue
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "detail": "SCHEDULE_REJECTED",
                "issue_id": exc.issue_id,
                "violations": exc.report.violations,
            },
        )
    scheduled = [tid for wave in approved.waves for tid in wave.task_ids]
    if scheduled:
        await session.execute(
            update(MissionTaskRow)
            .where(MissionTaskRow.mission_id == mission_id)
            .where(MissionTaskRow.task_id.in_(scheduled))
            .where(MissionTaskRow.status == "PENDING")
            .values(status="SCHEDULED")
        )
    # the trusted baseline is captured before any worker can run
    await BaselineManifestStore(session).ensure(mission_id, str(settings.repo_root))
    return approved


@router.post("/{mission_id}/qa/run")
async def run_qa(
    mission_id: MissionId, session: DbSession, launcher: Launcher, settings: AppSettings
) -> MissionQAPyramidSummary:
    lock = await _authority(session, launcher).get_active_lock(mission_id)
    results = [
        r
        for r in await load_worker_results(session, mission_id)
        if r.arch_version == lock.arch_version
    ]
    candidate = settings.candidate_worktree or settings.repo_root
    manifest = await BaselineManifestStore(session).ensure(mission_id, str(settings.repo_root))
    engine = HierarchicalQAEngine(session, launcher, Path(settings.repo_root))
    return await engine.run_full_pyramid(
        mission_id, f"{mission_id}-charter", lock.arch_version, results, str(candidate), manifest
    )


@router.get("/{mission_id}/qa")
async def get_qa(
    mission_id: MissionId, session: DbSession, launcher: Launcher, settings: AppSettings
) -> MissionQAPyramidSummary:
    engine = HierarchicalQAEngine(session, launcher, Path(settings.repo_root))
    latest = await engine.latest_summary(mission_id)
    if latest is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "NO_QA_REPORT")
    return latest


async def _granted_capabilities(
    session: AsyncSession, mission_id: str, tasks: list[ImplementationTaskNode]
) -> dict[str, set[str]]:
    """Ask the capability ACL which read scopes an implementation worker may be given."""
    acl = CapabilityACLEngine(session)
    granted: dict[str, set[str]] = {}
    for task in tasks:
        allowed: set[str] = set()
        for scope in task.read_scopes:
            decision = await acl.check_access(
                AccessCheckRequest(
                    mission_id=mission_id,
                    agent_id=f"scheduler-{task.task_id}",
                    agent_run_id=f"schedule-{task.task_id}",
                    role=AgentRole.IMPLEMENTATION_WORKER,
                    action=AccessAction.READ,
                    zone=HubZone.SUMMARY_NOTES,
                    branch_path=scope,
                    assigned_branch=scope,
                    task_id=task.task_id,
                )
            )
            if decision.allowed:
                allowed.add(scope)
        granted[task.task_id] = allowed
    return granted
