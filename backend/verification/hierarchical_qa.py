"""Five-level fresh-session QA pyramid with a protected baseline regression comparison."""

import asyncio
import os
import sys
import tempfile
import xml.etree.ElementTree as ElementTree
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Boolean, Integer, String, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from backend.architect.architect_engine import ArchitectAuthorityService
from backend.contracts import AuthorizedNoteSlice
from backend.contracts.issues import IssueCreate, IssueSeverity, IssueType
from backend.db.models import Base, MissionTaskRow, UTCDateTime, utcnow
from backend.issue_hub import IssueHubRepository
from backend.mission_engine.controller import AgentLauncherProtocol
from backend.orchestration._common import log_outcome
from backend.orchestration.dependency_graph import ImplementationTaskNode
from backend.orchestration.worker_allocator import WorkerExecutionResult, run_git
from backend.research_engine._common import charter_context, clamp, launch_role
from backend.verification.baseline_guard import (
    BaselineIntegrityResult,
    BaselineManifest,
    BaselineRegressionGuard,
)

QA_SCHEMA = {"passed": "boolean", "findings": "array"}
MAX_DIFF_CHARS = 20_000
DEFAULT_PYTEST_TIMEOUT = 600.0


class QALevel(StrEnum):
    L1_POINT_AND_SECURITY = "L1_POINT_AND_SECURITY"
    L2_GROUP_HANDLER = "L2_GROUP_HANDLER"
    L3_MODULE_INTEGRATION = "L3_MODULE_INTEGRATION"
    L4_BASELINE_REGRESSION = "L4_BASELINE_REGRESSION"
    L5_FINAL_VERIFIER = "L5_FINAL_VERIFIER"


class QALevelReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    level: QALevel
    subject_id: str
    reviewer_role: str
    passed: bool
    findings: list[str] = Field(default_factory=list)
    opened_issue_ids: list[str] = Field(default_factory=list)


class BaselineComparisonReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    integrity: BaselineIntegrityResult
    candidate_total: int
    candidate_failures: list[str]
    reference_failures: list[str]
    pre_existing_failures: list[str]
    newly_introduced_failures: list[str]
    execution_error: str = ""


class MissionQAPyramidSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mission_id: str
    arch_version: int
    level_reports: dict[QALevel, list[QALevelReport]]
    baseline_comparison: BaselineComparisonReport
    charter_accepted: bool
    opened_issue_ids: list[str]


class QAReportRow(Base):
    __tablename__ = "qa_reports"

    report_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    mission_id: Mapped[str] = mapped_column(String(64), index=True)
    arch_version: Mapped[int] = mapped_column(Integer)
    charter_accepted: Mapped[bool] = mapped_column(Boolean)
    summary_json: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class _QAOutput(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    passed: bool
    findings: list[str] = Field(default_factory=list)


class BaselineRunResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    total: int
    failures: list[str]
    error: str = ""


async def run_baseline_suite(
    root: Path, timeout: float = DEFAULT_PYTEST_TIMEOUT
) -> BaselineRunResult:
    """Run tests/baseline with pytest in `root` and report failing test ids from JUnit XML."""
    if not (root / "tests" / "baseline").is_dir():
        return BaselineRunResult(total=0, failures=[])
    with tempfile.TemporaryDirectory(prefix="agentforge-qa-") as tmp:
        report = Path(tmp) / "junit.xml"
        env = {**os.environ, "PYTHONPATH": str(root), "PYTHONDONTWRITEBYTECODE": "1"}
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "pytest",
            "tests/baseline",
            "-q",
            "-p",
            "no:cacheprovider",
            f"--junitxml={report}",
            cwd=root,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            output, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return BaselineRunResult(
                total=0, failures=["<baseline-suite-timeout>"], error="timeout"
            )
        if not report.is_file():
            tail = output.decode(errors="replace")[-300:]
            return BaselineRunResult(
                total=0, failures=["<baseline-suite-did-not-run>"], error=tail.strip()
            )
        tree = ElementTree.parse(report)
    total = 0
    failures: list[str] = []
    for case in tree.iter("testcase"):
        total += 1
        if case.find("failure") is not None or case.find("error") is not None:
            failures.append(f"{case.get('classname', '')}::{case.get('name', '')}")
    return BaselineRunResult(total=total, failures=sorted(failures))


class HierarchicalQAEngine:
    def __init__(
        self,
        session: AsyncSession,
        launcher: AgentLauncherProtocol,
        repo_root: Path,
        authority: ArchitectAuthorityService | None = None,
        guard: BaselineRegressionGuard | None = None,
        pytest_timeout: float = DEFAULT_PYTEST_TIMEOUT,
    ) -> None:
        self._session = session
        self._launcher = launcher
        self._repo = repo_root.resolve()
        self._authority = authority or ArchitectAuthorityService(session, launcher)
        self._issues = IssueHubRepository(session)
        self._guard = guard or BaselineRegressionGuard(self._issues)
        self._timeout = pytest_timeout

    async def run_full_pyramid(
        self,
        mission_id: str,
        charter_id: str,
        arch_version: int,
        worker_results: list[WorkerExecutionResult],
        candidate_worktree: str,
        baseline_manifest: BaselineManifest,
        approved_test_change_issue_id: str | None = None,
    ) -> MissionQAPyramidSummary:
        lock = await self._authority.assert_version_current(mission_id, arch_version)
        # fail fast and deterministically before any AI session is spent
        integrity = await self._guard.verify_integrity(
            candidate_worktree, baseline_manifest, approved_test_change_issue_id, mission_id
        )
        succeeded = [r for r in worker_results if r.status == "SUCCEEDED"]
        tasks = await self._load_tasks(mission_id, [r.task_id for r in succeeded])
        opened: list[str] = []
        levels: dict[QALevel, list[QALevelReport]] = {level: [] for level in QALevel}

        for result in succeeded:
            task = tasks[result.task_id]
            diff = await self._diff(result)
            for role, issue_type in (
                ("qa-agent", IssueType.IMPLEMENTATION_DEFECT),
                ("security-agent", IssueType.SECURITY_VULNERABILITY),
            ):
                levels[QALevel.L1_POINT_AND_SECURITY].append(
                    await self._review(
                        mission_id,
                        QALevel.L1_POINT_AND_SECURITY,
                        role,
                        "qa-point",
                        task.task_id,
                        self._task_notes(task, diff),
                        f"Review task {task.task_id} ({task.title}) against its acceptance "
                        "criteria using only the diff and criteria provided.",
                        issue_type,
                        opened,
                        task.task_id,
                    )
                )

        by_group: dict[str, list[ImplementationTaskNode]] = {}
        for task in tasks.values():
            by_group.setdefault(task.group_id, []).append(task)
        l1_by_task = {
            r.subject_id: r
            for r in levels[QALevel.L1_POINT_AND_SECURITY]
            if r.reviewer_role == "qa-agent"
        }
        for group_id, members in sorted(by_group.items()):
            levels[QALevel.L2_GROUP_HANDLER].append(
                await self._review(
                    mission_id,
                    QALevel.L2_GROUP_HANDLER,
                    "group-handler",
                    "qa-group",
                    group_id,
                    [
                        AuthorizedNoteSlice(
                            note_id=f"group-{group_id}",
                            path="group_tasks",
                            content="["
                            + ",".join(_task_brief(t, l1_by_task.get(t.task_id)) for t in members)
                            + "]",
                        )
                    ],
                    f"Verify the completed tasks of group {group_id} and their seams together.",
                    IssueType.IMPLEMENTATION_DEFECT,
                    opened,
                    None,
                )
            )

        group_summary = AuthorizedNoteSlice(
            note_id=f"groups-{mission_id}",
            path="group_reports",
            content=_reports_json(levels[QALevel.L2_GROUP_HANDLER]),
        )
        architecture = AuthorizedNoteSlice(
            note_id=lock.lock_id,
            path=f"locked_architecture_v{lock.arch_version}",
            content=lock.spec.model_dump_json(),
        )
        levels[QALevel.L3_MODULE_INTEGRATION].append(
            await self._review(
                mission_id,
                QALevel.L3_MODULE_INTEGRATION,
                "integration-qa",
                "qa-integration",
                f"architecture-v{lock.arch_version}",
                [architecture, group_summary],
                f"Verify cross-module contracts against locked architecture v{lock.arch_version}.",
                IssueType.IMPLEMENTATION_DEFECT,
                opened,
                None,
            )
        )

        comparison, l4 = await self._baseline_level(
            mission_id, candidate_worktree, integrity, opened
        )
        levels[QALevel.L4_BASELINE_REGRESSION].append(l4)

        _, charter_notes = await charter_context(self._session, mission_id)
        evidence = AuthorizedNoteSlice(
            note_id=f"evidence-{mission_id}",
            path="qa_evidence",
            content=_reports_json([r for level in list(QALevel)[:4] for r in levels[level]]),
        )
        levels[QALevel.L5_FINAL_VERIFIER].append(
            await self._review(
                mission_id,
                QALevel.L5_FINAL_VERIFIER,
                "final-verifier",
                "qa-final",
                charter_id,
                [*charter_notes, evidence],
                f"Decide whether the integrated deliverables satisfy charter {charter_id}.",
                IssueType.IMPLEMENTATION_DEFECT,
                opened,
                None,
            )
        )

        accepted = all(r.passed for reports in levels.values() for r in reports) and not (
            comparison.newly_introduced_failures
        )
        summary = MissionQAPyramidSummary(
            mission_id=mission_id,
            arch_version=arch_version,
            level_reports=levels,
            baseline_comparison=comparison,
            charter_accepted=accepted,
            opened_issue_ids=opened,
        )
        self._session.add(
            QAReportRow(
                report_id=uuid4().hex,
                mission_id=mission_id,
                arch_version=arch_version,
                charter_accepted=accepted,
                summary_json=summary.model_dump(mode="json"),
            )
        )
        await self._session.flush()
        await log_outcome(
            self._session,
            mission_id,
            name="hierarchical-qa",
            task_id=f"qa-{mission_id}-v{arch_version}",
            summary=f"QA pyramid finished: charter_accepted={accepted}, issues={len(opened)}",
            outstanding=opened,
            status="COMPLETED" if accepted else "FAILED",
            next_step="master verification stage gate",
        )
        return summary

    async def latest_summary(self, mission_id: str) -> MissionQAPyramidSummary | None:
        row = (
            await self._session.scalars(
                select(QAReportRow)
                .where(QAReportRow.mission_id == mission_id)
                .order_by(QAReportRow.created_at.desc(), QAReportRow.report_id)
                .limit(1)
            )
        ).first()
        return MissionQAPyramidSummary.model_validate(row.summary_json) if row else None

    # --- levels ---------------------------------------------------------------------------

    async def _review(
        self,
        mission_id: str,
        level: QALevel,
        role: str,
        mode: str,
        subject_id: str,
        notes: list[AuthorizedNoteSlice],
        objective: str,
        issue_type: IssueType,
        opened: list[str],
        affected_task_id: str | None,
    ) -> QALevelReport:
        result = await launch_role(
            self._launcher,
            role=role,
            mode=mode,
            mission_id=mission_id,
            task_id=f"{mode}-{subject_id}",
            instructions=objective,
            objective=objective,
            notes=notes,
            schema=QA_SCHEMA,
            output_model=_QAOutput,
        )
        output = _QAOutput.model_validate(result.structured_output)
        findings = [clamp(f, 500) for f in output.findings[:20]]
        issue_ids: list[str] = []
        if not output.passed:
            findings = findings or ["reviewer rejected without details"]
            issue_ids.append(
                await self._open_defect(
                    mission_id,
                    issue_type,
                    f"{level.value} rejected {subject_id}",
                    "; ".join(findings),
                    affected_task_id,
                    role,
                )
            )
            opened.extend(issue_ids)
        return QALevelReport(
            level=level,
            subject_id=subject_id,
            reviewer_role=role,
            passed=output.passed,
            findings=findings,
            opened_issue_ids=issue_ids,
        )

    async def _baseline_level(
        self,
        mission_id: str,
        candidate_worktree: str,
        integrity: BaselineIntegrityResult,
        opened: list[str],
    ) -> tuple[BaselineComparisonReport, QALevelReport]:
        candidate_root = Path(candidate_worktree).resolve()
        if candidate_root == self._repo:
            candidate = reference = await run_baseline_suite(candidate_root, self._timeout)
        else:
            candidate, reference = await asyncio.gather(
                run_baseline_suite(candidate_root, self._timeout),
                run_baseline_suite(self._repo, self._timeout),
            )
        before = set(reference.failures)
        pre_existing = sorted(f for f in candidate.failures if f in before)
        introduced = sorted(f for f in candidate.failures if f not in before)
        comparison = BaselineComparisonReport(
            integrity=integrity,
            candidate_total=candidate.total,
            candidate_failures=candidate.failures,
            reference_failures=reference.failures,
            pre_existing_failures=pre_existing,
            newly_introduced_failures=introduced,
            execution_error=candidate.error,
        )
        issue_ids = [
            await self._open_defect(
                mission_id,
                IssueType.IMPLEMENTATION_DEFECT,
                f"Baseline regression: {name}",
                f"{name} passes on the reference tree but fails on the candidate",
                None,
                "baseline-runner",
            )
            for name in introduced
        ]
        opened.extend(issue_ids)
        report = QALevelReport(
            level=QALevel.L4_BASELINE_REGRESSION,
            subject_id="tests/baseline",
            reviewer_role="baseline-runner",
            passed=not introduced,
            findings=[f"new failure: {n}" for n in introduced[:20]]
            + [f"pre-existing failure: {n}" for n in pre_existing[:20]],
            opened_issue_ids=issue_ids,
        )
        return comparison, report

    # --- helpers ---------------------------------------------------------------------------

    async def _load_tasks(
        self, mission_id: str, task_ids: list[str]
    ) -> dict[str, ImplementationTaskNode]:
        if not task_ids:
            return {}
        rows = await self._session.scalars(
            select(MissionTaskRow)
            .where(MissionTaskRow.mission_id == mission_id)
            .where(MissionTaskRow.task_id.in_(task_ids))
            .where(MissionTaskRow.status.notin_(["SUPERSEDED", "INVALIDATED"]))
            .order_by(MissionTaskRow.id)
        )
        found: dict[str, ImplementationTaskNode] = {}
        for row in rows:
            data: dict[str, Any] = {**row.node_json, "status": row.status}
            found[row.task_id] = ImplementationTaskNode.model_validate(data)
        missing = sorted(set(task_ids) - set(found))
        if missing:
            raise LookupError(f"no persisted task definition for {missing}")
        return found

    async def _diff(self, result: WorkerExecutionResult) -> str:
        if not result.commit_sha or result.commit_sha == result.base_commit:
            return ""
        out = await run_git("diff", result.base_commit, result.commit_sha, cwd=self._repo)
        return clamp(out, MAX_DIFF_CHARS)

    @staticmethod
    def _task_notes(task: ImplementationTaskNode, diff: str) -> list[AuthorizedNoteSlice]:
        return [
            AuthorizedNoteSlice(
                note_id=f"criteria-{task.task_id}",
                path="acceptance_criteria",
                content="\n".join(task.acceptance_criteria),
            ),
            AuthorizedNoteSlice(
                note_id=f"diff-{task.task_id}", path="task_diff", content=diff or "(no changes)"
            ),
        ]

    async def _open_defect(
        self,
        mission_id: str,
        issue_type: IssueType,
        title: str,
        detail: str,
        task_id: str | None,
        reviewer: str,
    ) -> str:
        issue = await self._issues.open_issue(
            mission_id,
            IssueCreate(
                issue_type=issue_type,
                severity=IssueSeverity.MANDATORY,
                title=clamp(title, 255),
                description=clamp(detail or title, 8000),
                affected_task_id=task_id,
                recommended_action="Master triage and route to a specialist fixer.",
            ),
            opened_by_agent_id=f"qa-{reviewer}",
            opened_by_run_id=f"qa-{mission_id}-{uuid4().hex[:8]}",
            opened_by_role="VERIFIER",
        )
        return issue.issue_id


class _Brief(BaseModel):
    task_id: str
    title: str
    acceptance_criteria: list[str]
    l1_passed: bool | None
    l1_findings: list[str]


def _task_brief(task: ImplementationTaskNode, report: QALevelReport | None) -> str:
    return _Brief(
        task_id=task.task_id,
        title=task.title,
        acceptance_criteria=task.acceptance_criteria,
        l1_passed=None if report is None else report.passed,
        l1_findings=[] if report is None else report.findings,
    ).model_dump_json()


def _reports_json(reports: list[QALevelReport]) -> str:
    return "[" + ",".join(r.model_dump_json(exclude={"opened_issue_ids"}) for r in reports) + "]"


__all__ = [
    "BaselineComparisonReport",
    "BaselineRunResult",
    "HierarchicalQAEngine",
    "MissionQAPyramidSummary",
    "QALevel",
    "QALevelReport",
    "QAReportRow",
    "run_baseline_suite",
]
