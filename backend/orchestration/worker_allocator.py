"""Isolated Git worktree workers: allocate, run a fresh implementer, audit scope, release."""

import asyncio
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Integer, String, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from backend.architect.architect_engine import ArchitectAuthorityService
from backend.contracts import AgentTaskPacket, AuthorizedNoteSlice
from backend.contracts.architecture import StaleArchitectureVersionError
from backend.contracts.issues import IssueCreate, IssueSeverity, IssueType
from backend.contracts.permissions import AccessAction, AgentRole, HubZone, path_within
from backend.db.models import Base, MissionTaskRow, UTCDateTime, utcnow
from backend.issue_hub import IssueHubRepository
from backend.knowledge_hub import SummaryNoteService
from backend.mission_engine.controller import AgentLauncherProtocol
from backend.orchestration._common import log_outcome
from backend.orchestration.backend_scheduler import ExecutionWave
from backend.orchestration.dependency_graph import ImplementationTaskNode, within_any
from backend.research_engine._common import clamp, scoped_access

BASELINE_PREFIX = "tests/baseline"
TEST_PREFIXES = ["tests/unit", "tests/integration"]
IMPLEMENT_SCHEMA = {
    "status": "string",
    "summary": "string",
    "issue_type": "string",
    "issue_detail": "string",
}
IMPLEMENT_INSTRUCTIONS = (
    "Implement exactly this task inside the working directory. Modify only the owned paths "
    "and task-scoped unit or integration tests. Never touch tests/baseline. When blocked by a "
    "missing dependency, an architecture gap or a permission need, stop and report it with "
    "status BLOCKED instead of redesigning anything."
)
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_BLOCK_TYPES = {
    "ARCHITECTURE_CHANGE": IssueType.ARCHITECTURE_CHANGE,
    "MISSING_DEPENDENCY": IssueType.MISSING_DEPENDENCY,
    "PERMISSION_REQUEST": IssueType.PERMISSION_ESCALATION,
}
_SKIP_TASK_STATUS = ["SUPERSEDED", "INVALIDATED", "MERGED"]
_GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
_IDENTITY = ["-c", "user.name=agentforge-worker", "-c", "user.email=worker@agentforge.invalid"]


class GitCommandError(RuntimeError):
    pass


class WorktreeLease(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    lease_id: str
    mission_id: str
    task_id: str
    arch_version: int
    worktree_path: str
    branch_name: str
    base_commit: str
    owned_paths: list[str]


class WorkerExecutionResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str
    mission_id: str
    arch_version: int
    status: Literal["SUCCEEDED", "SCOPE_VIOLATION", "STALE_ARCH_VERSION", "BLOCKED", "FAILED"]
    lease_id: str
    worktree_path: str
    branch_name: str
    base_commit: str
    commit_sha: str | None = None
    changed_paths: list[str] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)
    summary: str = ""
    opened_issue_ids: list[str] = Field(default_factory=list)


class WaveExecutionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    wave_index: int
    arch_version: int
    results: list[WorkerExecutionResult]
    succeeded_task_ids: list[str]
    failed_task_ids: list[str]
    opened_issue_ids: list[str]


class WorktreeLeaseRow(Base):
    __tablename__ = "worktree_leases"

    lease_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    mission_id: Mapped[str] = mapped_column(String(64), index=True)
    task_id: Mapped[str] = mapped_column(String(128))
    arch_version: Mapped[int] = mapped_column(Integer)
    worktree_path: Mapped[str] = mapped_column(String(1024))
    branch_name: Mapped[str] = mapped_column(String(300))
    base_commit: Mapped[str] = mapped_column(String(64))
    owned_paths: Mapped[list[str]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class _WorkerOutput(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    status: Literal["DONE", "BLOCKED"]
    summary: str = ""
    issue_type: str = ""
    issue_detail: str = ""


async def run_git(*args: str, cwd: Path) -> str:
    """Run git without a shell. Arguments are separate argv entries, never interpolated."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=cwd,
        env={**os.environ, **_GIT_ENV},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise GitCommandError(f"git {args[0]} failed: {err.decode(errors='replace').strip()[:500]}")
    return out.decode(errors="replace")


def _safe_id(kind: str, value: str) -> str:
    if not _SAFE_ID.fullmatch(value) or ".." in value or value.endswith(".lock"):
        raise ValueError(f"unsafe {kind}: {value!r}")
    return value


def _lease(row: WorktreeLeaseRow) -> WorktreeLease:
    return WorktreeLease(
        lease_id=row.lease_id,
        mission_id=row.mission_id,
        task_id=row.task_id,
        arch_version=row.arch_version,
        worktree_path=row.worktree_path,
        branch_name=row.branch_name,
        base_commit=row.base_commit,
        owned_paths=list(row.owned_paths),
    )


def audit_paths(changed: list[str], owned_paths: list[str]) -> list[str]:
    """Violations for every changed path that is out of scope or inside the protected baseline."""
    violations: list[str] = []
    for path in sorted(set(changed)):
        if within_any(path, [BASELINE_PREFIX]):
            violations.append(f"BASELINE_TAMPER {path}")
        elif not (within_any(path, owned_paths) or within_any(path, TEST_PREFIXES)):
            violations.append(f"OUT_OF_SCOPE {path}")
    return violations


def parse_status_paths(porcelain_z: str) -> list[str]:
    """Paths from `git status --porcelain=v1 -z`, including both sides of renames and copies."""
    tokens = porcelain_z.split("\0")
    paths: list[str] = []
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) < 4:
            continue
        paths.append(entry[3:])
        if entry[0] in "RC" and i < len(tokens) and tokens[i]:
            paths.append(tokens[i])
            i += 1
    return paths


async def load_worker_results(
    session: AsyncSession, mission_id: str
) -> list[WorkerExecutionResult]:
    rows = await session.scalars(
        select(WorktreeLeaseRow)
        .where(WorktreeLeaseRow.mission_id == mission_id)
        .order_by(WorktreeLeaseRow.created_at, WorktreeLeaseRow.lease_id)
    )
    return [WorkerExecutionResult.model_validate(r.result_json) for r in rows if r.result_json]


class WorktreeWorkerAllocator:
    def __init__(
        self,
        session: AsyncSession,
        launcher: AgentLauncherProtocol,
        repo_root: Path,
        worktree_root: Path,
        authority: ArchitectAuthorityService | None = None,
    ) -> None:
        self._session = session
        self._launcher = launcher
        self._repo = repo_root.resolve()
        self._root = worktree_root.resolve()
        self._authority = authority or ArchitectAuthorityService(session, launcher)
        self._issues = IssueHubRepository(session)
        self._git_admin = asyncio.Lock()

    async def allocate_worktree(
        self, mission_id: str, task: ImplementationTaskNode, base_ref: str
    ) -> WorktreeLease:
        mission = _safe_id("mission id", mission_id)
        task_id = _safe_id("task id", task.task_id)
        if base_ref.startswith("-") or not base_ref.strip():
            raise ValueError(f"unsafe base ref: {base_ref!r}")
        path = (self._root / mission / task_id).resolve()
        if not path.is_relative_to(self._root):
            raise ValueError("worktree path escapes the worktree root")
        branch = f"wt/{mission}/{task_id}"
        async with self._git_admin:
            base_commit = (
                await run_git("rev-parse", "--verify", f"{base_ref}^{{commit}}", cwd=self._repo)
            ).strip()
            path.parent.mkdir(parents=True, exist_ok=True)
            await run_git("worktree", "add", "-b", branch, str(path), base_commit, cwd=self._repo)
        row = WorktreeLeaseRow(
            lease_id=uuid4().hex,
            mission_id=mission_id,
            task_id=task_id,
            arch_version=task.arch_version,
            worktree_path=str(path),
            branch_name=branch,
            base_commit=base_commit,
            owned_paths=list(task.owned_paths),
        )
        self._session.add(row)
        await self._session.flush()
        return _lease(row)

    async def execute_wave(
        self,
        mission_id: str,
        wave: ExecutionWave,
        tasks_by_id: dict[str, ImplementationTaskNode],
        base_ref: str,
    ) -> WaveExecutionSummary:
        unknown = [t for t in wave.task_ids if t not in tasks_by_id]
        if unknown:
            raise ValueError(f"wave references unknown tasks: {unknown}")
        tasks = [tasks_by_id[t] for t in wave.task_ids]
        for task in tasks:  # fence stale work before anything is provisioned
            await self._authority.assert_version_current(mission_id, task.arch_version)

        leases: list[WorktreeLease] = []
        notes: list[list[AuthorizedNoteSlice]] = []
        for task in tasks:
            leases.append(await self.allocate_worktree(mission_id, task, base_ref))
            notes.append(await self._read_notes(mission_id, task))
            await self._set_task_status(mission_id, task.task_id, "IN_PROGRESS")

        outcomes = await asyncio.gather(
            *(
                self._run_worker(t, lease, n)
                for t, lease, n in zip(tasks, leases, notes, strict=True)
            ),
            return_exceptions=True,
        )

        results: list[WorkerExecutionResult] = []
        for task, lease, outcome in zip(tasks, leases, outcomes, strict=True):
            results.append(await self._accept(mission_id, wave.wave_index, task, lease, outcome))
        succeeded = [r.task_id for r in results if r.status == "SUCCEEDED"]
        summary = WaveExecutionSummary(
            wave_index=wave.wave_index,
            arch_version=tasks[0].arch_version if tasks else 0,
            results=results,
            succeeded_task_ids=succeeded,
            failed_task_ids=[r.task_id for r in results if r.status != "SUCCEEDED"],
            opened_issue_ids=[i for r in results for i in r.opened_issue_ids],
        )
        await log_outcome(
            self._session,
            mission_id,
            name="worktree-worker-allocator",
            task_id=f"wave-{mission_id}-{wave.wave_index}",
            summary=(
                f"Wave {wave.wave_index}: {len(succeeded)} succeeded, "
                f"{len(summary.failed_task_ids)} failed"
            ),
            outputs=[r.branch_name for r in results if r.status == "SUCCEEDED"],
            outstanding=summary.failed_task_ids,
            next_step="hierarchical QA",
        )
        return summary

    async def release_worktree(self, lease: WorktreeLease, delete_branch: bool = False) -> None:
        async with self._git_admin:
            try:
                await run_git("worktree", "remove", "--force", lease.worktree_path, cwd=self._repo)
            except GitCommandError:
                if Path(lease.worktree_path).exists():
                    raise
            await run_git("worktree", "prune", cwd=self._repo)
            if delete_branch:
                await run_git("branch", "-D", lease.branch_name, cwd=self._repo)
        await self._session.execute(
            update(WorktreeLeaseRow)
            .where(WorktreeLeaseRow.lease_id == lease.lease_id)
            .values(status="RELEASED")
        )

    async def list_results(self, mission_id: str) -> list[WorkerExecutionResult]:
        return await load_worker_results(self._session, mission_id)

    # --- worker execution -----------------------------------------------------------------

    async def _read_notes(
        self, mission_id: str, task: ImplementationTaskNode
    ) -> list[AuthorizedNoteSlice]:
        if not task.read_scopes:
            return []
        async with scoped_access(
            self._session,
            mission_id,
            role=AgentRole.IMPLEMENTATION_WORKER,
            name="implementer",
            task_id=task.task_id,
            read=task.read_scopes,
        ) as access:
            notes: list[AuthorizedNoteSlice] = []
            for note in await SummaryNoteService(self._session).get_summaries(mission_id):
                if any(path_within(note.branch_path, s) for s in task.read_scopes):
                    await access.require(AccessAction.READ, HubZone.SUMMARY_NOTES, note.branch_path)
                    notes.append(
                        AuthorizedNoteSlice(
                            note_id=note.note_id, path=note.branch_path, content=note.summary
                        )
                    )
        return notes

    async def _run_worker(
        self, task: ImplementationTaskNode, lease: WorktreeLease, notes: list[AuthorizedNoteSlice]
    ) -> _WorkerOutput:
        """One fresh disposable session; touches no database state so waves can run in parallel."""
        packet = AgentTaskPacket(
            packet_id=f"implement-{uuid4().hex}",
            mission_id=lease.mission_id,
            task_id=task.task_id,
            agent_role="implementer",
            role_instructions=IMPLEMENT_INSTRUCTIONS,
            objective=(
                f"[mode:implement] {IMPLEMENT_INSTRUCTIONS}\nTask: {task.title}\n"
                f"Working directory: {lease.worktree_path}\n"
                f"Owned paths: {', '.join(task.owned_paths)}\n"
                f"Acceptance criteria:\n- " + "\n- ".join(task.acceptance_criteria)
            ),
            authorized_notes=notes,
            evidence_refs=[],
            charter_constraints=[],
            expected_output_schema=dict(IMPLEMENT_SCHEMA),
            allowed_write_scopes=[*task.owned_paths, *TEST_PREFIXES],
            untrusted_sources=[],
        )
        result = await self._launcher.launch_fresh_agent(packet, _WorkerOutput)
        return _WorkerOutput.model_validate(result.structured_output)

    async def _accept(
        self,
        mission_id: str,
        wave_index: int,
        task: ImplementationTaskNode,
        lease: WorktreeLease,
        outcome: _WorkerOutput | BaseException,
    ) -> WorkerExecutionResult:
        base: dict[str, Any] = {
            "task_id": task.task_id,
            "mission_id": mission_id,
            "arch_version": task.arch_version,
            "lease_id": lease.lease_id,
            "worktree_path": lease.worktree_path,
            "branch_name": lease.branch_name,
            "base_commit": lease.base_commit,
        }
        cwd = Path(lease.worktree_path)
        try:
            if isinstance(outcome, BaseException):
                if isinstance(outcome, asyncio.CancelledError):
                    raise outcome
                result = WorkerExecutionResult(
                    **base, status="FAILED", summary=clamp(f"worker failed: {outcome!r}", 500)
                )
            else:
                result = await self._judge(mission_id, wave_index, task, lease, outcome, base, cwd)
        except StaleArchitectureVersionError as exc:
            result = WorkerExecutionResult(**base, status="STALE_ARCH_VERSION", summary=str(exc))
        except (GitCommandError, OSError) as exc:
            result = WorkerExecutionResult(
                **base, status="FAILED", summary=clamp(f"worktree audit failed: {exc}", 500)
            )
        if result.status != "SUCCEEDED":
            # removing the worktree and its branch discards every unaccepted edit
            await self.release_worktree(lease, delete_branch=True)
        await self._session.execute(
            update(WorktreeLeaseRow)
            .where(WorktreeLeaseRow.lease_id == lease.lease_id)
            .values(result_json=result.model_dump(mode="json"))
        )
        await self._set_task_status(
            mission_id, task.task_id, "COMPLETED" if result.status == "SUCCEEDED" else "FAILED"
        )
        return result

    async def _judge(
        self,
        mission_id: str,
        wave_index: int,
        task: ImplementationTaskNode,
        lease: WorktreeLease,
        output: _WorkerOutput,
        base: dict[str, Any],
        cwd: Path,
    ) -> WorkerExecutionResult:
        await self._authority.assert_version_current(mission_id, task.arch_version)
        changed = await self._changed_paths(cwd, lease.base_commit)
        violations = audit_paths(changed, task.owned_paths)
        if violations:
            issue = await self._open_issue(
                mission_id,
                wave_index,
                task,
                IssueType.IMPLEMENTATION_DEFECT,
                f"Scope violation by task {task.task_id}",
                "; ".join(violations),
            )
            return WorkerExecutionResult(
                **base,
                status="SCOPE_VIOLATION",
                changed_paths=changed,
                violations=violations,
                summary="worker changed files outside its scope",
                opened_issue_ids=[issue],
            )
        if output.status == "BLOCKED":
            issue_type = _BLOCK_TYPES.get(output.issue_type)
            if issue_type is None:
                return WorkerExecutionResult(
                    **base,
                    status="FAILED",
                    summary=f"worker reported unsupported issue type {output.issue_type!r}",
                )
            issue = await self._open_issue(
                mission_id,
                wave_index,
                task,
                issue_type,
                f"Task {task.task_id} is blocked",
                output.issue_detail or output.summary or "worker reported a blocker",
            )
            return WorkerExecutionResult(
                **base, status="BLOCKED", summary=output.summary, opened_issue_ids=[issue]
            )
        commit = await self._commit(cwd, task, lease.base_commit)
        return WorkerExecutionResult(
            **base,
            status="SUCCEEDED",
            commit_sha=commit,
            changed_paths=changed,
            summary=output.summary or "task implemented",
        )

    async def _changed_paths(self, cwd: Path, base_commit: str) -> list[str]:
        status = await run_git("status", "--porcelain=v1", "-z", "--untracked-files=all", cwd=cwd)
        diff = await run_git("diff", "--name-only", "-z", base_commit, cwd=cwd)
        return sorted({*parse_status_paths(status), *(p for p in diff.split("\0") if p)})

    @staticmethod
    async def _commit(cwd: Path, task: ImplementationTaskNode, base_commit: str) -> str:
        await run_git("add", "-A", cwd=cwd)
        staged = await run_git("diff", "--cached", "--name-only", cwd=cwd)
        if staged.strip():
            message = f"task {task.task_id}: {clamp(task.title, 120)}"
            await run_git(*_IDENTITY, "commit", "-q", "-m", message, cwd=cwd)
        return (await run_git("rev-parse", "HEAD", cwd=cwd)).strip() or base_commit

    async def _open_issue(
        self,
        mission_id: str,
        wave_index: int,
        task: ImplementationTaskNode,
        issue_type: IssueType,
        title: str,
        detail: str,
    ) -> str:
        issue = await self._issues.open_issue(
            mission_id,
            IssueCreate(
                issue_type=issue_type,
                severity=IssueSeverity.MANDATORY,
                title=clamp(title, 255),
                description=clamp(detail, 8000),
                affected_task_id=task.task_id,
                evidence_refs=[f"worktree:{mission_id}/{task.task_id}"],
                recommended_action="Master triage and route to the owning specialist.",
            ),
            opened_by_agent_id="worktree-worker-allocator",
            opened_by_run_id=f"wave-{mission_id}-{wave_index}",
            opened_by_role="MASTER",
        )
        return issue.issue_id

    async def _set_task_status(self, mission_id: str, task_id: str, status: str) -> None:
        await self._session.execute(
            update(MissionTaskRow)
            .where(MissionTaskRow.mission_id == mission_id)
            .where(MissionTaskRow.task_id == task_id)
            .where(MissionTaskRow.status.notin_(_SKIP_TASK_STATUS))
            .values(status=status)
        )


__all__ = [
    "GitCommandError",
    "WaveExecutionSummary",
    "WorkerExecutionResult",
    "WorktreeLease",
    "WorktreeLeaseRow",
    "WorktreeWorkerAllocator",
    "load_worker_results",
]
