"""Recursive task splitting with a split, verify, fix loop and a deterministic DAG gate."""

from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.architect.architect_engine import ArchitectAuthorityService
from backend.contracts import AuthorizedNoteSlice
from backend.contracts.architecture import ArchitectureLockRecord
from backend.contracts.issues import IssueCreate, IssueSeverity, IssueType
from backend.contracts.mission import NonBlank
from backend.db.models import MissionTaskRow
from backend.issue_hub import IssueHubRepository
from backend.issue_hub.approvals import is_approved_test_change
from backend.mission_engine.controller import AgentLauncherProtocol
from backend.orchestration._common import log_outcome
from backend.orchestration.dependency_graph import (
    CriticalPathMetrics,
    CyclicDependencyError,
    DuplicateTaskError,
    ImplementationTaskNode,
    TaskDependencyGraph,
    within_any,
)
from backend.orchestration.implementation_planner import VerifiedImplementationPlan
from backend.research_engine._common import charter_context, clamp, launch_role

BASELINE_PREFIX = "tests/baseline"
MAX_RECURSION_DEPTH = 3
SPLIT_SCHEMA = {"tasks": "array"}
VERIFY_SCHEMA = {"passed": "boolean", "defects": "array", "uncovered_domains": "array"}
SPLIT_INSTRUCTIONS = (
    "Split the verified implementation plan into logical task groups and atomic leaf tasks. "
    "Every task needs task_id, group_id, module, title, owned_paths, read_scopes, depends_on, "
    "estimated_minutes and measurable acceptance_criteria. Tasks without an ordering edge must "
    "own disjoint paths. Never give a task write ownership of tests/baseline."
)
RECURSE_INSTRUCTIONS = (
    "The given task is too large. Split it into smaller leaf tasks of the same group and module "
    "whose owned paths stay inside the original task paths. Dependencies may only point at "
    "sibling subtasks."
)
FIX_INSTRUCTIONS = (
    "Repair only the listed defects. Return the complete corrected task list for the failed "
    "groups and modules you are given and nothing else."
)
VERIFY_INSTRUCTIONS = (
    "Verify the task decomposition against the plan and the mission charter: 100% requirement "
    "coverage, no missing integration task, disjoint owned paths for tasks without an ordering "
    "edge, valid dependency edges, measurable acceptance criteria, safe parallelizability, no "
    "oversized monolithic task and no trivially fragmented micro-tasks. Never edit the tasks."
)


class TaskSplitEscalationError(Exception):
    def __init__(self, issue_id: str, defects: list[str]) -> None:
        super().__init__(f"task decomposition failed verification: {'; '.join(defects)[:500]}")
        self.issue_id = issue_id
        self.defects = defects


class SplitDefectItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    group_id: str | None = None
    module: str | None = None
    detail: str
    source: Literal["DETERMINISTIC", "AI"]


class SplitVerificationVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    defects: list[SplitDefectItem]
    uncovered_requirements: list[str] = Field(default_factory=list)
    attempts: int = 1


class VerifiedTaskDAG(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    dag_id: str
    mission_id: str
    arch_version: int
    groups: list[str]
    tasks: list[ImplementationTaskNode]
    metrics: CriticalPathMetrics
    verifier_verdict: SplitVerificationVerdict


class RawTask(BaseModel):
    """A splitter task before the backend stamps the architecture version."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: NonBlank
    group_id: NonBlank
    module: NonBlank
    title: NonBlank
    owned_paths: list[NonBlank] = Field(min_length=1)
    read_scopes: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    estimated_minutes: int = Field(ge=1)
    acceptance_criteria: list[NonBlank] = Field(min_length=1)
    test_change_issue_id: str | None = None


class _SplitOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tasks: list[RawTask] = Field(min_length=1)


class _AIDefect(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    code: str = "AI_DEFECT"
    group_slug: str | None = None
    detail: str


class _AIReport(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    passed: bool
    defects: list[_AIDefect] = Field(default_factory=list)
    uncovered_domains: list[str] = Field(default_factory=list)


def _defect(code: str, task: ImplementationTaskNode, detail: str) -> SplitDefectItem:
    return SplitDefectItem(
        code=code,
        group_id=task.group_id,
        module=task.module,
        detail=detail,
        source="DETERMINISTIC",
    )


def _stamp(raw: RawTask, arch_version: int) -> ImplementationTaskNode:
    return ImplementationTaskNode(arch_version=arch_version, **raw.model_dump())


class TaskDAGBuilder:
    def __init__(
        self,
        session: AsyncSession,
        launcher: AgentLauncherProtocol,
        authority: ArchitectAuthorityService | None = None,
        max_leaf_minutes: int = 90,
    ) -> None:
        self._session = session
        self._launcher = launcher
        self._authority = authority or ArchitectAuthorityService(session, launcher)
        self._issues = IssueHubRepository(session)
        self._max_leaf = max_leaf_minutes

    async def split_and_verify_dag(
        self,
        mission_id: str,
        verified_plan: VerifiedImplementationPlan,
        max_split_retries: int = 3,
    ) -> VerifiedTaskDAG:
        if verified_plan.status != "VERIFIED":
            raise ValueError("only a VERIFIED implementation plan can be split")
        if max_split_retries < 0:
            raise ValueError("max_split_retries must not be negative")
        lock = await self._authority.assert_version_current(mission_id, verified_plan.arch_version)
        _, charter_notes = await charter_context(self._session, mission_id)
        notes = [*charter_notes, self._plan_note(verified_plan)]

        tasks = await self._initial_split(mission_id, verified_plan, notes)
        retries = 0
        while True:
            tasks = await self._expand_oversized(mission_id, tasks, notes, verified_plan)
            defects, metrics = await self._check(mission_id, lock, verified_plan, tasks)
            verdict = await self._verify_ai(mission_id, tasks, notes, defects)
            if verdict.passed and metrics is not None and not defects:
                return await self._persist(
                    mission_id,
                    lock,
                    tasks,
                    metrics,
                    verdict.model_copy(update={"attempts": retries + 1}),
                )
            merged = [*defects, *verdict.defects]
            if retries >= max_split_retries:
                await self._escalate(mission_id, merged, retries)
            tasks = await self._fix(mission_id, verified_plan, tasks, merged, notes)
            retries += 1

    # --- splitting -----------------------------------------------------------------------

    @staticmethod
    def _plan_note(plan: VerifiedImplementationPlan) -> AuthorizedNoteSlice:
        return AuthorizedNoteSlice(
            note_id=plan.plan_id,
            path="verified_plan",
            content=plan.model_dump_json(include={"sections", "arch_version"}),
        )

    async def _initial_split(
        self,
        mission_id: str,
        plan: VerifiedImplementationPlan,
        notes: list[AuthorizedNoteSlice],
    ) -> list[ImplementationTaskNode]:
        result = await launch_role(
            self._launcher,
            role="task-splitter",
            mode="task-split",
            mission_id=mission_id,
            task_id=f"task-split-{plan.plan_id}",
            instructions=SPLIT_INSTRUCTIONS,
            objective=SPLIT_INSTRUCTIONS,
            notes=notes,
            schema=SPLIT_SCHEMA,
            output_model=_SplitOutput,
        )
        return [
            _stamp(t, plan.arch_version)
            for t in _SplitOutput.model_validate(result.structured_output).tasks
        ]

    async def _expand_oversized(
        self,
        mission_id: str,
        tasks: list[ImplementationTaskNode],
        notes: list[AuthorizedNoteSlice],
        plan: VerifiedImplementationPlan,
    ) -> list[ImplementationTaskNode]:
        for _ in range(MAX_RECURSION_DEPTH):
            big = [t for t in tasks if t.estimated_minutes > self._max_leaf]
            if not big:
                break
            changed = False
            for parent in big:
                subtasks = await self._recurse(mission_id, parent, tasks, notes, plan)
                if subtasks is not None:
                    tasks = self._replace_with_subtasks(tasks, parent, subtasks)
                    changed = True
            if not changed:
                break
        return tasks

    async def _recurse(
        self,
        mission_id: str,
        parent: ImplementationTaskNode,
        tasks: list[ImplementationTaskNode],
        notes: list[AuthorizedNoteSlice],
        plan: VerifiedImplementationPlan,
    ) -> list[ImplementationTaskNode] | None:
        result = await launch_role(
            self._launcher,
            role="task-splitter",
            mode="task-recurse",
            mission_id=mission_id,
            task_id=f"task-recurse-{parent.task_id}",
            instructions=RECURSE_INSTRUCTIONS,
            objective=f"{RECURSE_INSTRUCTIONS}\nMaximum minutes per task: {self._max_leaf}",
            notes=[
                *(n for n in notes if n.path == "charter"),
                AuthorizedNoteSlice(
                    note_id=parent.task_id, path="oversized_task", content=parent.model_dump_json()
                ),
            ],
            schema=SPLIT_SCHEMA,
            output_model=_SplitOutput,
        )
        subs = [
            _stamp(t, plan.arch_version)
            for t in _SplitOutput.model_validate(result.structured_output).tasks
        ]
        taken = {t.task_id for t in tasks if t.task_id != parent.task_id}
        sub_ids = {s.task_id for s in subs}
        valid = (
            len(subs) >= 2
            and len(sub_ids) == len(subs)
            and not sub_ids & taken
            and all(
                s.group_id == parent.group_id
                and s.module == parent.module
                and set(s.depends_on) <= sub_ids - {s.task_id}
                and s.estimated_minutes < parent.estimated_minutes
                and all(within_any(p, parent.owned_paths) for p in s.owned_paths)
                for s in subs
            )
        )
        return subs if valid else None

    @staticmethod
    def _replace_with_subtasks(
        tasks: list[ImplementationTaskNode],
        parent: ImplementationTaskNode,
        subs: list[ImplementationTaskNode],
    ) -> list[ImplementationTaskNode]:
        sub_ids = {s.task_id for s in subs}
        depended_on = {d for s in subs for d in s.depends_on}
        sinks = sorted(sub_ids - depended_on)
        rewired = [
            s.model_copy(update={"depends_on": sorted({*s.depends_on, *parent.depends_on})})
            if not s.depends_on
            else s
            for s in subs
        ]
        out: list[ImplementationTaskNode] = []
        for task in tasks:
            if task.task_id == parent.task_id:
                out.extend(rewired)
            elif parent.task_id in task.depends_on:
                deps = sorted({*(d for d in task.depends_on if d != parent.task_id), *sinks})
                out.append(task.model_copy(update={"depends_on": deps}))
            else:
                out.append(task)
        return out

    # --- verification ---------------------------------------------------------------------

    async def _check(
        self,
        mission_id: str,
        lock: ArchitectureLockRecord,
        plan: VerifiedImplementationPlan,
        tasks: list[ImplementationTaskNode],
    ) -> tuple[list[SplitDefectItem], CriticalPathMetrics | None]:
        defects: list[SplitDefectItem] = []
        by_id = {t.task_id: t for t in tasks}
        metrics: CriticalPathMetrics | None = None
        try:
            metrics = TaskDependencyGraph.validate_and_compute_metrics(tasks)
        except (CyclicDependencyError, DuplicateTaskError) as exc:
            defects.append(
                SplitDefectItem(code="INVALID_GRAPH", detail=str(exc), source="DETERMINISTIC")
            )
        if metrics is not None:
            for a, b in metrics.file_conflict_pairs:
                for task_id, other in ((a, b), (b, a)):
                    defects.append(
                        SplitDefectItem(
                            code="FILE_CONFLICT",
                            group_id=by_id[task_id].group_id,
                            module=by_id[task_id].module,
                            detail=f"{task_id} and {other} own overlapping paths without ordering",
                            source="DETERMINISTIC",
                        )
                    )
        modules = set(lock.spec.module_names())
        planned = {s.module for s in plan.sections}
        for module in sorted(planned - {t.module for t in tasks}):
            defects.append(
                SplitDefectItem(
                    code="UNCOVERED_MODULE",
                    module=module,
                    detail=f"plan module {module} has no tasks",
                    source="DETERMINISTIC",
                )
            )
        for task in tasks:
            if task.module not in modules:
                defects.append(
                    _defect(
                        "UNKNOWN_MODULE",
                        task,
                        f"{task.task_id} targets unknown module {task.module}",
                    )
                )
            if task.estimated_minutes > self._max_leaf:
                defects.append(
                    _defect(
                        "OVERSIZED_TASK",
                        task,
                        f"{task.task_id} needs {task.estimated_minutes} min "
                        f"(limit {self._max_leaf})",
                    )
                )
            if any(within_any(p, [BASELINE_PREFIX]) for p in task.owned_paths) and not (
                task.test_change_issue_id
                and await is_approved_test_change(
                    self._issues, mission_id, task.test_change_issue_id
                )
            ):
                defects.append(
                    _defect(
                        "BASELINE_OWNERSHIP",
                        task,
                        f"{task.task_id} claims write ownership of {BASELINE_PREFIX} "
                        "without an approved TEST_CHANGE issue",
                    )
                )
        return defects, metrics

    async def _verify_ai(
        self,
        mission_id: str,
        tasks: list[ImplementationTaskNode],
        notes: list[AuthorizedNoteSlice],
        deterministic: list[SplitDefectItem],
    ) -> SplitVerificationVerdict:
        candidate = AuthorizedNoteSlice(
            note_id=f"dag-{uuid4().hex[:12]}",
            path="candidate_tasks",
            content="[" + ",".join(t.model_dump_json() for t in tasks) + "]",
        )
        result = await launch_role(
            self._launcher,
            role="split-verifier",
            mode="task-verify",
            mission_id=mission_id,
            task_id=f"task-verify-{uuid4().hex[:12]}",
            instructions=VERIFY_INSTRUCTIONS,
            objective=VERIFY_INSTRUCTIONS,
            notes=[*notes, candidate],
            schema=VERIFY_SCHEMA,
            output_model=_AIReport,
        )
        ai = _AIReport.model_validate(result.structured_output)
        defects = [
            SplitDefectItem(
                code=d.code,
                group_id=d.group_slug,
                module=None,
                detail=d.detail,
                source="AI",
            )
            for d in ai.defects
        ]
        passed = ai.passed and not ai.defects and not ai.uncovered_domains and not deterministic
        return SplitVerificationVerdict(
            passed=passed, defects=defects, uncovered_requirements=ai.uncovered_domains
        )

    # --- repair ---------------------------------------------------------------------------

    async def _fix(
        self,
        mission_id: str,
        plan: VerifiedImplementationPlan,
        tasks: list[ImplementationTaskNode],
        defects: list[SplitDefectItem],
        notes: list[AuthorizedNoteSlice],
    ) -> list[ImplementationTaskNode]:
        groups = {d.group_id for d in defects if d.group_id}
        modules = {d.module for d in defects if d.module}
        failed = [t for t in tasks if t.group_id in groups or t.module in modules]
        whole_tree = not failed or any(d.group_id is None and d.module is None for d in defects)
        if whole_tree:
            failed = list(tasks)
            groups = {t.group_id for t in tasks}
        failed_ids = {t.task_id for t in failed}
        outside_ids = sorted(t.task_id for t in tasks if t.task_id not in failed_ids)
        report = AuthorizedNoteSlice(
            note_id=f"defects-{uuid4().hex[:12]}",
            path="defects",
            content="[" + ",".join(d.model_dump_json() for d in defects) + "]",
        )
        subtree = AuthorizedNoteSlice(
            note_id=f"failed-{uuid4().hex[:12]}",
            path="failed_subtree",
            content="[" + ",".join(t.model_dump_json() for t in failed) + "]",
        )
        ids = AuthorizedNoteSlice(
            note_id=f"ids-{uuid4().hex[:12]}",
            path="external_task_ids",
            content=", ".join(outside_ids),
        )
        result = await launch_role(
            self._launcher,
            role="task-splitter",
            mode="task-split-fix",
            mission_id=mission_id,
            task_id=f"task-fix-{uuid4().hex[:12]}",
            instructions=FIX_INSTRUCTIONS,
            objective=(
                f"{FIX_INSTRUCTIONS}\nFailed groups: {sorted(groups)}\n"
                f"Failed modules: {sorted(modules)}"
            ),
            notes=[*(n for n in notes if n.path == "charter"), subtree, report, ids],
            schema=SPLIT_SCHEMA,
            output_model=_SplitOutput,
        )
        fixed = [
            _stamp(t, plan.arch_version)
            for t in _SplitOutput.model_validate(result.structured_output).tasks
        ]
        for task in fixed:
            if not whole_tree and task.group_id not in groups and task.module not in modules:
                raise TaskSplitScopeError(
                    f"fixer returned task {task.task_id} outside failed scope"
                )
        return [t for t in tasks if t.task_id not in failed_ids] + fixed

    async def _escalate(
        self, mission_id: str, defects: list[SplitDefectItem], retries: int
    ) -> None:
        texts = [f"[{d.code}] {d.detail}" for d in defects]
        issue = await self._issues.open_issue(
            mission_id,
            IssueCreate(
                issue_type=IssueType.PLANNING_ESCALATION,
                severity=IssueSeverity.MANDATORY,
                title="Task decomposition failed verification after bounded repairs",
                description=clamp(
                    f"After {retries} repairs the DAG still fails: {'; '.join(texts)}", 8000
                ),
                evidence_refs=[],
                recommended_action="Master triage: re-plan the decomposition manually.",
            ),
            opened_by_agent_id="task-dag-builder",
            opened_by_run_id=f"task-split-{mission_id}",
            opened_by_role="MASTER",
        )
        raise TaskSplitEscalationError(issue.issue_id, texts)

    # --- persistence -----------------------------------------------------------------------

    async def _persist(
        self,
        mission_id: str,
        lock: ArchitectureLockRecord,
        tasks: list[ImplementationTaskNode],
        metrics: CriticalPathMetrics,
        verdict: SplitVerificationVerdict,
    ) -> VerifiedTaskDAG:
        dag_id = uuid4().hex
        await self._session.execute(
            update(MissionTaskRow)
            .where(MissionTaskRow.mission_id == mission_id)
            .where(MissionTaskRow.status.notin_(["MERGED", "SUPERSEDED"]))
            .values(status="SUPERSEDED")
        )
        ordered = sorted(tasks, key=lambda t: metrics.topological_order.index(t.task_id))
        for task in ordered:
            self._session.add(
                MissionTaskRow(
                    mission_id=mission_id,
                    dag_id=dag_id,
                    task_id=task.task_id,
                    group_id=task.group_id,
                    module=task.module,
                    arch_version=task.arch_version,
                    status=task.status,
                    node_json=task.model_dump(mode="json"),
                )
            )
        await self._session.flush()
        dag = VerifiedTaskDAG(
            dag_id=dag_id,
            mission_id=mission_id,
            arch_version=lock.arch_version,
            groups=sorted({t.group_id for t in tasks}),
            tasks=ordered,
            metrics=metrics,
            verifier_verdict=verdict,
        )
        await log_outcome(
            self._session,
            mission_id,
            name="task-dag-builder",
            task_id=f"dag-{dag_id}",
            summary=(
                f"Verified task DAG with {len(tasks)} tasks for architecture v{lock.arch_version}"
            ),
            outputs=[f"task_dag:{dag_id}"],
            next_step="adaptive scheduling",
        )
        return dag

    async def load_latest_dag(self, mission_id: str) -> list[ImplementationTaskNode]:
        """Tasks of the newest DAG with their persisted statuses (empty when none exists)."""
        newest = await self._session.scalar(
            select(MissionTaskRow.dag_id)
            .where(MissionTaskRow.mission_id == mission_id)
            .order_by(MissionTaskRow.id.desc())
            .limit(1)
        )
        if newest is None:
            return []
        return await load_dag_tasks(self._session, mission_id, newest)


class TaskSplitScopeError(Exception):
    """A split fixer returned tasks outside the failed subtree."""


async def load_dag_tasks(
    session: AsyncSession, mission_id: str, dag_id: str
) -> list[ImplementationTaskNode]:
    rows = await session.scalars(
        select(MissionTaskRow)
        .where(MissionTaskRow.mission_id == mission_id, MissionTaskRow.dag_id == dag_id)
        .order_by(MissionTaskRow.id)
    )
    nodes: list[ImplementationTaskNode] = []
    for row in rows:
        data: dict[str, Any] = dict(row.node_json)
        data["status"] = row.status
        nodes.append(ImplementationTaskNode.model_validate(data))
    return nodes


__all__ = [
    "ImplementationTaskNode",
    "SplitVerificationVerdict",
    "TaskDAGBuilder",
    "TaskSplitEscalationError",
    "TaskSplitScopeError",
    "VerifiedTaskDAG",
    "load_dag_tasks",
]
