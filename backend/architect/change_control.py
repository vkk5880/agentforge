"""Master-governed ARCHITECTURE_CHANGE evaluation, version bump and replan directive."""

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.architect.architect_engine import ArchitectAuthorityService
from backend.contracts import AuthorizedNoteSlice
from backend.contracts.architecture import ArchitectureLockRecord, ArchitectureSpec
from backend.contracts.issues import IssueRecord, IssueStatus, IssueTransitionRequest, IssueType
from backend.contracts.mission import NonBlank
from backend.contracts.permissions import AgentRole, HubZone
from backend.db.models import MissionTaskRow
from backend.issue_hub import IssueHubRepository
from backend.mission_engine.controller import AgentLauncherProtocol
from backend.research_engine._common import (
    charter_context,
    clamp,
    launch_role,
    log_completion,
    scoped_access,
    write_json,
)

CHANGE_SCHEMA = {
    "decision": "string",
    "rationale": "string",
    "updated_spec": "object",
    "affected_modules": "array",
    "research_request": "string",
}
CHANGE_INSTRUCTIONS = (
    "Evaluate the architecture change request against the locked architecture and the issue "
    "evidence. APPROVE only with a complete updated architecture and the affected module "
    "names. REJECT with a rationale, or answer NEEDS_INVESTIGATION and state the missing "
    "research in research_request."
)
_ACTOR = "architect-change-controller"
_ACTOR_ROLE = "ARCHITECT"
_TRIAGED = frozenset({IssueStatus.TRIAGED, IssueStatus.ASSIGNED})
_UNMERGED_EXCLUDED = frozenset({"MERGED", "INVALIDATED"})


class ArchitectureChangeRejectedError(ValueError):
    """The change issue is not eligible for evaluation (wrong type or not Master-triaged)."""


class ArchitectureChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    summary: NonBlank
    affected_modules: list[NonBlank] = Field(min_length=1)
    evidence: str = ""


class ReplanDirective(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mission_id: str
    from_version: int
    to_version: int
    affected_modules: list[str]
    invalidated_task_ids: list[str]
    requires_master_reapproval: bool


class ArchitectureChangeDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    issue_id: str
    decision: Literal["APPROVE", "REJECT", "NEEDS_INVESTIGATION"]
    previous_arch_version: int
    new_arch_version: int | None
    rationale: str
    replan_directive: ReplanDirective | None


class _ChangeOutput(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    decision: Literal["APPROVE", "REJECT", "NEEDS_INVESTIGATION"]
    rationale: str = ""
    updated_spec: ArchitectureSpec | None = None
    affected_modules: list[str] = Field(default_factory=list)
    research_request: str = ""

    @field_validator("updated_spec", mode="before")
    @classmethod
    def _empty_means_none(cls, value: object) -> object:
        return None if value == {} else value

    @model_validator(mode="after")
    def _approval_complete(self) -> Self:
        if self.decision == "APPROVE" and (self.updated_spec is None or not self.affected_modules):
            raise ValueError("an APPROVE needs an updated architecture and affected modules")
        return self


class ArchitectureChangeController:
    def __init__(
        self,
        session: AsyncSession,
        launcher: AgentLauncherProtocol,
        authority: ArchitectAuthorityService | None = None,
    ) -> None:
        self._session = session
        self._launcher = launcher
        self._authority = authority or ArchitectAuthorityService(session, launcher)
        self._issues = IssueHubRepository(session)

    async def evaluate_change_issue(
        self,
        mission_id: str,
        issue_id: str,
        request: ArchitectureChangeRequest,
        master_triage_run_id: str,
    ) -> ArchitectureChangeDecision:
        issue = await self._issues.get_issue(mission_id, issue_id)
        self._check_eligible(issue, master_triage_run_id)
        lock = await self._authority.get_active_lock(mission_id)
        notes = await self._authority.research_notes(mission_id)
        output = await self._ask_architect(mission_id, lock, issue, request, notes)

        if output.decision == "APPROVE":
            assert output.updated_spec is not None
            known = set(lock.spec.module_names()) | set(output.updated_spec.module_names())
            unknown = sorted(set(output.affected_modules) - known)
            if unknown:
                return await self._decline(
                    mission_id, issue, lock, "REJECT", f"unknown affected modules: {unknown}"
                )
            verdict = await self._authority.run_review_pass(
                mission_id, output.updated_spec, notes, mode="architecture-change-review"
            )
            if verdict.verdict != "PASS":
                return await self._decline(
                    mission_id,
                    issue,
                    lock,
                    "REJECT",
                    f"independent review failed: {'; '.join(verdict.defects)}",
                )
            new_lock = await self._authority.lock_version(
                mission_id, output.updated_spec, verdict, master_triage_run_id
            )
            directive = await self.invalidate_stale_tasks_and_build_replan(
                mission_id, lock.arch_version, new_lock, output.affected_modules
            )
            await self._finish_fixed(issue, new_lock)
            return ArchitectureChangeDecision(
                issue_id=issue_id,
                decision="APPROVE",
                previous_arch_version=lock.arch_version,
                new_arch_version=new_lock.arch_version,
                rationale=output.rationale or "approved",
                replan_directive=directive,
            )
        rationale = output.rationale or output.decision
        if output.decision == "NEEDS_INVESTIGATION" and output.research_request:
            rationale = f"{rationale} | research request: {output.research_request}"
        return await self._decline(mission_id, issue, lock, output.decision, rationale)

    async def invalidate_stale_tasks_and_build_replan(
        self,
        mission_id: str,
        superseded_version: int,
        new_lock: ArchitectureLockRecord,
        affected_modules: list[str],
    ) -> ReplanDirective:
        affected = set(affected_modules)
        rows = await self._session.scalars(
            select(MissionTaskRow)
            .where(MissionTaskRow.mission_id == mission_id)
            .where(MissionTaskRow.arch_version == superseded_version)
            .order_by(MissionTaskRow.id)
        )
        invalidated: list[str] = []
        for row in rows:
            if row.module in affected and row.status not in _UNMERGED_EXCLUDED:
                row.status = "INVALIDATED"
                invalidated.append(row.task_id)
        await self._session.flush()
        directive = ReplanDirective(
            mission_id=mission_id,
            from_version=superseded_version,
            to_version=new_lock.arch_version,
            affected_modules=sorted(affected),
            invalidated_task_ids=invalidated,
            requires_master_reapproval=True,
        )
        async with scoped_access(
            self._session,
            mission_id,
            role=AgentRole.MASTER,
            name="architect-replan",
            task_id=f"architecture-replan-{mission_id}-v{new_lock.arch_version}",
        ) as access:
            path = f"architecture/replan_v{new_lock.arch_version}.json"
            await write_json(
                self._session,
                access,
                HubZone.ACCESS_CONTROL_DECISIONS,
                path,
                directive,
                f"Replan directive v{superseded_version} to v{new_lock.arch_version}",
            )
            await log_completion(
                self._session,
                access,
                summary=(
                    f"Architecture v{superseded_version} superseded by v{new_lock.arch_version}; "
                    f"{len(invalidated)} tasks invalidated"
                ),
                outputs=[path],
                next_step="master re-approval and replanning",
            )
        return directive

    @staticmethod
    def _check_eligible(issue: IssueRecord, master_triage_run_id: str) -> None:
        if not master_triage_run_id.strip():
            raise ArchitectureChangeRejectedError("a Master triage run id is required")
        if issue.issue_type is not IssueType.ARCHITECTURE_CHANGE:
            raise ArchitectureChangeRejectedError("issue is not an ARCHITECTURE_CHANGE issue")
        if issue.status not in _TRIAGED:
            raise ArchitectureChangeRejectedError(
                f"issue must be Master-triaged (TRIAGED or ASSIGNED), found {issue.status.value}"
            )

    async def _ask_architect(
        self,
        mission_id: str,
        lock: ArchitectureLockRecord,
        issue: IssueRecord,
        request: ArchitectureChangeRequest,
        notes: list[AuthorizedNoteSlice],
    ) -> _ChangeOutput:
        _, charter_notes = await charter_context(self._session, mission_id)
        evidence = AuthorizedNoteSlice(
            note_id=f"change-{issue.issue_id}",
            path="change_request",
            content=request.model_dump_json(),
        )
        current = AuthorizedNoteSlice(
            note_id=lock.lock_id,
            path=f"locked_architecture_v{lock.arch_version}",
            content=lock.spec.model_dump_json(),
        )
        result = await launch_role(
            self._launcher,
            role="architect",
            mode="architecture-change",
            mission_id=mission_id,
            task_id=f"architecture-change-{issue.issue_id}",
            instructions=CHANGE_INSTRUCTIONS,
            objective=(
                f"{CHANGE_INSTRUCTIONS}\nIssue: {issue.title}\n{clamp(issue.description, 2000)}"
            ),
            notes=[*charter_notes, current, evidence, *notes],
            schema=CHANGE_SCHEMA,
            output_model=_ChangeOutput,
        )
        return _ChangeOutput.model_validate(result.structured_output)

    async def _decline(
        self,
        mission_id: str,
        issue: IssueRecord,
        lock: ArchitectureLockRecord,
        decision: Literal["REJECT", "NEEDS_INVESTIGATION"],
        rationale: str,
    ) -> ArchitectureChangeDecision:
        await self._step(issue, IssueStatus.BLOCKED, clamp(rationale, 3900))
        return ArchitectureChangeDecision(
            issue_id=issue.issue_id,
            decision=decision,
            previous_arch_version=lock.arch_version,
            new_arch_version=None,
            rationale=rationale,
            replan_directive=None,
        )

    async def _finish_fixed(self, issue: IssueRecord, new_lock: ArchitectureLockRecord) -> None:
        current = (await self._issues.get_issue(issue.mission_id, issue.issue_id)).status
        if current is IssueStatus.TRIAGED:
            await self._step(issue, IssueStatus.ASSIGNED, "assigned to architect")
        await self._step(issue, IssueStatus.IN_PROGRESS, "architect evaluating")
        await self._step(
            issue,
            IssueStatus.FIXED,
            f"architecture v{new_lock.arch_version} locked ({new_lock.lock_id})",
            refs=[f"architecture_lock:{new_lock.lock_id}"],
        )

    async def _step(
        self,
        issue: IssueRecord,
        target: IssueStatus,
        note: str,
        refs: list[str] | None = None,
    ) -> None:
        await self._issues.transition_issue(
            issue.mission_id,
            issue.issue_id,
            IssueTransitionRequest(
                to_status=target,
                actor_agent_id=_ACTOR,
                actor_run_id=f"architect-change-{issue.issue_id}",
                actor_role=_ACTOR_ROLE,
                note=note,
                assigned_role="architect"
                if target in (IssueStatus.ASSIGNED, IssueStatus.IN_PROGRESS)
                else None,
                fix_artifact_refs=refs or [],
            ),
        )
