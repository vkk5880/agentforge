"""Deterministic capacity and conflict validation plus the bounded AI rejection-feedback loop."""

from datetime import datetime
from itertools import combinations
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Integer, String
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from backend.agent_runtime import OutputValidationError
from backend.architect.architect_engine import ArchitectAuthorityService
from backend.contracts.issues import IssueCreate, IssueSeverity, IssueType
from backend.contracts.permissions import path_within
from backend.db.models import Base, UTCDateTime, utcnow
from backend.issue_hub import IssueHubRepository
from backend.mission_engine.controller import AgentLauncherProtocol
from backend.orchestration._common import log_outcome
from backend.orchestration.ai_scheduler import AISchedulerAdapter, ScheduleProposal
from backend.orchestration.dependency_graph import ImplementationTaskNode, paths_overlap
from backend.orchestration.task_splitter import VerifiedTaskDAG
from backend.research_engine._common import clamp

_NOT_SCHEDULABLE = frozenset({"INVALIDATED", "SUPERSEDED", "MERGED"})


class SchedulingEscalationError(ValueError):
    def __init__(self, issue_id: str, report: "ScheduleRejectionReport") -> None:
        super().__init__(f"schedule rejected after bounded attempts: {report.violations[:3]}")
        self.issue_id = issue_id
        self.report = report


class CapacityEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    c_api: int = Field(ge=0)
    c_budget: int = Field(ge=0)
    c_runtime: int = Field(ge=0)
    c_project: int = Field(ge=0)


class ExecutionWave(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    wave_index: int = Field(ge=0)
    task_ids: list[str]
    worker_roles: dict[str, str] = Field(default_factory=dict)
    risk_notes: dict[str, str] = Field(default_factory=dict)


class ApprovedExecutionSchedule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schedule_id: str
    mission_id: str
    arch_version: int
    c_max: int
    waves: list[ExecutionWave]


class ScheduleRejectionReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    valid: Literal[False] = False
    violations: list[str]
    conflicting_tasks: list[tuple[str, str]]
    unmet_dependencies: dict[str, list[str]]
    capacity_ceiling: int


class ExecutionScheduleRow(Base):
    __tablename__ = "execution_schedules"

    schedule_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    mission_id: Mapped[str] = mapped_column(String(64), index=True)
    arch_version: Mapped[int] = mapped_column(Integer)
    c_max: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="APPROVED")
    schedule_json: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class BackendCapacityValidator:
    @staticmethod
    def compute_c_max(envelope: CapacityEnvelope, ready_task_count: int) -> tuple[int, int]:
        c_max = min(envelope.c_api, envelope.c_budget, envelope.c_runtime, envelope.c_project)
        return c_max, min(c_max, max(ready_task_count, 0))

    @staticmethod
    def pending_tasks(
        dag: VerifiedTaskDAG | list[ImplementationTaskNode], completed_task_ids: set[str]
    ) -> list[ImplementationTaskNode]:
        tasks = dag.tasks if isinstance(dag, VerifiedTaskDAG) else dag
        return [
            t
            for t in tasks
            if t.task_id not in completed_task_ids and t.status not in _NOT_SCHEDULABLE
        ]

    def validate_proposal(
        self,
        dag: VerifiedTaskDAG,
        completed_task_ids: set[str],
        proposal: ScheduleProposal,
        envelope: CapacityEnvelope,
        granted_capabilities: dict[str, set[str]],
    ) -> ApprovedExecutionSchedule | ScheduleRejectionReport:
        pending = {t.task_id: t for t in self.pending_tasks(dag, completed_task_ids)}
        ready = [t for t in pending.values() if set(t.depends_on) <= completed_task_ids]
        c_max, _ = self.compute_c_max(envelope, len(ready))
        violations: list[str] = []
        conflicts: list[tuple[str, str]] = []
        unmet: dict[str, list[str]] = {}
        wave_of: dict[str, int] = {}

        for index, wave in enumerate(proposal.waves):
            if not wave:
                violations.append(f"EMPTY_WAVE wave {index} has no tasks")
            if len(wave) > c_max:
                violations.append(
                    f"CAPACITY_EXCEEDED wave {index} has {len(wave)} tasks, C_max is {c_max}"
                )
            for item in wave:
                if item.task_id not in pending:
                    reason = (
                        "ALREADY_COMPLETED" if item.task_id in completed_task_ids else "UNKNOWN"
                    )
                    violations.append(f"{reason}_TASK {item.task_id} cannot be scheduled")
                elif item.task_id in wave_of:
                    violations.append(f"DUPLICATE_TASK {item.task_id} is scheduled twice")
                else:
                    wave_of[item.task_id] = index
        for task_id in sorted(set(pending) - set(wave_of)):
            violations.append(f"OMITTED_TASK {task_id} is pending but not scheduled")

        for task_id, index in wave_of.items():
            missing = [
                d
                for d in pending[task_id].depends_on
                if d not in completed_task_ids and wave_of.get(d, index) >= index
            ]
            if missing:
                unmet[task_id] = sorted(missing)
                violations.append(f"UNMET_DEPENDENCY {task_id} before {sorted(missing)}")

        for index, wave in enumerate(proposal.waves):
            members = sorted({i.task_id for i in wave if wave_of.get(i.task_id) == index})
            for a, b in combinations(members, 2):
                if any(
                    paths_overlap(pa, pb)
                    for pa in pending[a].owned_paths
                    for pb in pending[b].owned_paths
                ):
                    conflicts.append((a, b))
                    violations.append(f"FILE_CONFLICT {a} and {b} share paths in wave {index}")

        for task_id in sorted(wave_of):
            grants = granted_capabilities.get(task_id, set())
            for scope in pending[task_id].read_scopes:
                if not any(path_within(scope, g) for g in grants):
                    violations.append(
                        f"UNAUTHORIZED_READ_SCOPE {task_id} lacks a grant for {scope}"
                    )

        if violations:
            return ScheduleRejectionReport(
                violations=violations,
                conflicting_tasks=conflicts,
                unmet_dependencies=unmet,
                capacity_ceiling=c_max,
            )
        waves = [
            ExecutionWave(
                wave_index=i,
                task_ids=[item.task_id for item in wave],
                worker_roles={item.task_id: item.worker_role for item in wave},
                risk_notes={item.task_id: item.risk for item in wave},
            )
            for i, wave in enumerate(proposal.waves)
        ]
        return ApprovedExecutionSchedule(
            schedule_id=uuid4().hex,
            mission_id=dag.mission_id,
            arch_version=dag.arch_version,
            c_max=c_max,
            waves=waves,
        )


class AdaptiveSchedulerCoordinator:
    def __init__(
        self,
        session: AsyncSession,
        launcher: AgentLauncherProtocol,
        authority: ArchitectAuthorityService | None = None,
        validator: BackendCapacityValidator | None = None,
    ) -> None:
        self._session = session
        self._adapter = AISchedulerAdapter(launcher)
        self._authority = authority or ArchitectAuthorityService(session, launcher)
        self._validator = validator or BackendCapacityValidator()
        self._issues = IssueHubRepository(session)

    async def build_approved_schedule(
        self,
        dag: VerifiedTaskDAG,
        completed_task_ids: set[str],
        envelope: CapacityEnvelope,
        granted_capabilities: dict[str, set[str]],
        max_attempts: int = 3,
    ) -> ApprovedExecutionSchedule:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        await self._authority.assert_version_current(dag.mission_id, dag.arch_version)
        pending = self._validator.pending_tasks(dag, completed_task_ids)
        ready = [t for t in pending if set(t.depends_on) <= completed_task_ids]
        ceilings = self._validator.compute_c_max(envelope, len(ready))
        if not pending:
            return await self._persist(
                ApprovedExecutionSchedule(
                    schedule_id=uuid4().hex,
                    mission_id=dag.mission_id,
                    arch_version=dag.arch_version,
                    c_max=ceilings[0],
                    waves=[],
                )
            )
        rejection: ScheduleRejectionReport | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                proposal = await self._adapter.propose_schedule(
                    dag.mission_id, pending, completed_task_ids, ceilings, rejection, attempt
                )
            except OutputValidationError as exc:
                rejection = ScheduleRejectionReport(
                    violations=[f"MALFORMED_PROPOSAL {exc}"[:500]],
                    conflicting_tasks=[],
                    unmet_dependencies={},
                    capacity_ceiling=ceilings[0],
                )
                continue
            verdict = self._validator.validate_proposal(
                dag, completed_task_ids, proposal, envelope, granted_capabilities
            )
            if isinstance(verdict, ApprovedExecutionSchedule):
                return await self._persist(verdict)
            rejection = verdict
        assert rejection is not None
        issue = await self._issues.open_issue(
            dag.mission_id,
            IssueCreate(
                issue_type=IssueType.SCHEDULING_ESCALATION,
                severity=IssueSeverity.MANDATORY,
                title="Scheduler could not produce a valid schedule",
                description=clamp(
                    f"{max_attempts} proposals were rejected. Final report: "
                    f"{rejection.model_dump_json()}",
                    8000,
                ),
                evidence_refs=[f"task_dag:{dag.dag_id}"],
                recommended_action="Master triage: adjust capacity or the task decomposition.",
            ),
            opened_by_agent_id="adaptive-scheduler",
            opened_by_run_id=f"schedule-{dag.dag_id}",
            opened_by_role="MASTER",
        )
        raise SchedulingEscalationError(issue.issue_id, rejection)

    async def _persist(self, schedule: ApprovedExecutionSchedule) -> ApprovedExecutionSchedule:
        self._session.add(
            ExecutionScheduleRow(
                schedule_id=schedule.schedule_id,
                mission_id=schedule.mission_id,
                arch_version=schedule.arch_version,
                c_max=schedule.c_max,
                schedule_json=schedule.model_dump(mode="json"),
            )
        )
        await self._session.flush()
        await log_outcome(
            self._session,
            schedule.mission_id,
            name="adaptive-scheduler",
            task_id=f"schedule-{schedule.schedule_id}",
            summary=(
                f"Approved schedule with {len(schedule.waves)} waves "
                f"(C_max={schedule.c_max}, architecture v{schedule.arch_version})"
            ),
            outputs=[f"execution_schedule:{schedule.schedule_id}"],
            next_step="worktree execution",
        )
        return schedule
