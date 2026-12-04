"""Stage 08: three-artifact research integration and the Master research stage approval gate."""

from typing import Literal, Protocol, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts import (
    AuthorizedNoteSlice,
    MissionCharter,
    MissionStage,
    UntrustedContentItem,
)
from backend.contracts.issues import IssueCreate, IssueSeverity, IssueStatus, IssueType
from backend.contracts.permissions import AccessAction, AgentRole, HubZone
from backend.issue_hub import IssueHubRepository, MasterStageIssueGate
from backend.knowledge_hub import (
    CrossAgentRequestQueue,
    KnowledgeHubRepository,
    SharedWatchlistService,
    SummaryNoteService,
    SummaryNoteWrite,
)
from backend.knowledge_hub.summary_notes import MAX_SUMMARY_CHARS
from backend.mission_engine.controller import AgentLauncherProtocol
from backend.research_engine._common import (
    RESEARCH,
    launch_role,
    log_completion,
    note_of,
    read_artifact,
    scoped_access,
    write_json,
)
from backend.research_engine.point_challenger_loop import FinalizedResearchPoint

STAGE_GATE_TARGET = "RESEARCH_APPROVAL"
LIBRARY_INDEX_PATH = "Research/Index/library_index.json"
DECISIONS_PATH = "research/technical_decisions.json"
PACKAGE_PATH = "research/approved_package.json"
INTEGRATE_SCHEMA = {
    "library_index": "array",
    "summary_notes": "array",
    "technical_decisions": "string",
    "unresolved_limitations": "array",
}
APPROVAL_SCHEMA = {"approved": "boolean", "rework_groups": "array", "rationale": "string"}
_INTEGRATE_INSTRUCTIONS = (
    "Consolidate the finalized research points into a library index, concise per-group summary "
    "notes that cite point ids, and the technical decisions and unresolved items."
)
_APPROVE_INSTRUCTIONS = (
    "Review the consolidated research package against the mission charter. Approve only when "
    "every charter area is covered. Otherwise name the research groups that need rework."
)
_BLOCKING = frozenset(
    {
        IssueStatus.OPEN,
        IssueStatus.TRIAGED,
        IssueStatus.ASSIGNED,
        IssueStatus.IN_PROGRESS,
        IssueStatus.BLOCKED,
        IssueStatus.FIXED,
        IssueStatus.VERIFYING,
        IssueStatus.REOPENED,
    }
)


class IntegrationOutputError(ValueError):
    pass


class StageTransitioner(Protocol):
    async def transition_stage(self, mission_id: str, target_stage: MissionStage) -> object: ...


class LibraryIndexEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    point_id: str
    hub_path: str
    evidence_pointers: list[str] = Field(default_factory=list)


class GroupSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    group_slug: str
    summary: str = Field(min_length=1, max_length=900)
    evidence_point_ids: list[str] = Field(min_length=1)


class IntegrationOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    library_index: list[LibraryIndexEntry] = Field(min_length=1)
    summary_notes: list[GroupSummary] = Field(min_length=1)
    technical_decisions: str = Field(min_length=1)
    unresolved_limitations: list[str] = Field(default_factory=list)


class MasterApproval(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    approved: bool
    rework_groups: list[str] = Field(default_factory=list)
    rationale: str = ""

    @model_validator(mode="after")
    def _gap_named(self) -> Self:
        if not self.approved and not self.rework_groups:
            raise ValueError("a rejection must name the groups that need rework")
        return self


class ApprovedResearchPackage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mission_id: str
    charter_version: int
    package_version: int
    library_index_path: str
    summary_notes_paths: list[str]
    technical_decisions_path: str
    unresolved_limitations: list[str]
    finalized_point_ids: list[str]


class ResearchPackageApprovalResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["APPROVED", "BLOCKED_BY_ISSUES", "REWORK_REQUIRED"]
    package: ApprovedResearchPackage | None
    blocking_issue_ids: list[str]
    rework_groups: list[str]


def _blocked(ids: list[str]) -> ResearchPackageApprovalResult:
    return ResearchPackageApprovalResult(
        status="BLOCKED_BY_ISSUES", package=None, blocking_issue_ids=ids, rework_groups=[]
    )


def _rework(groups: list[str]) -> ResearchPackageApprovalResult:
    return ResearchPackageApprovalResult(
        status="REWORK_REQUIRED", package=None, blocking_issue_ids=[], rework_groups=groups
    )


class ResearchIntegrator:
    def __init__(
        self,
        session: AsyncSession,
        launcher: AgentLauncherProtocol,
        stage_controller: StageTransitioner,
        gate: MasterStageIssueGate | None = None,
    ) -> None:
        self._session = session
        self._launcher = launcher
        self._stages = stage_controller
        self._gate = gate or MasterStageIssueGate(session, launcher)
        self._issues = IssueHubRepository(session)
        self._hub = KnowledgeHubRepository(session)

    async def integrate_and_approve(
        self,
        mission_id: str,
        charter: MissionCharter,
        finalized_points: list[FinalizedResearchPoint],
    ) -> ResearchPackageApprovalResult:
        if not finalized_points:
            raise ValueError("at least one finalized point is required")
        early = await self._preflight(mission_id, finalized_points)
        if early is not None:
            return early

        output = await self._integrate(mission_id, finalized_points)
        groups = sorted({p.group_slug for p in finalized_points})
        summary_paths = await self._persist_outputs(mission_id, finalized_points, output)

        approval, master_run_id = await self._master_review(mission_id, charter, groups)
        if not approval.approved:
            unknown = sorted(set(approval.rework_groups) - set(groups))
            if unknown:
                raise IntegrationOutputError(f"master named unknown groups: {unknown}")
            for group in approval.rework_groups:
                await self._issues.open_issue(
                    mission_id,
                    IssueCreate(
                        issue_type=IssueType.RESEARCH_GAP,
                        severity=IssueSeverity.MANDATORY,
                        title=f"Research rework needed for group {group}",
                        description=(approval.rationale or "Master found a coverage gap")[:8000],
                        evidence_refs=[LIBRARY_INDEX_PATH],
                        recommended_action=f"Re-research group {group}.",
                    ),
                    opened_by_agent_id="research-integrator-service",
                    opened_by_run_id=master_run_id,
                    opened_by_role="MASTER",
                )
            return _rework(list(approval.rework_groups))

        evaluation = await self._gate.evaluate_stage_gate(
            mission_id, STAGE_GATE_TARGET, master_run_id
        )
        if not evaluation.passed:
            ids = [
                *evaluation.blocking_issue_ids,
                *evaluation.unverified_fixed_ids,
                *evaluation.undecided_optional_ids,
                *evaluation.requires_user_approval_ids,
            ]
            return _blocked(ids)

        package = await self._lock_package(
            mission_id, charter, finalized_points, output, summary_paths
        )
        await self._stages.transition_stage(mission_id, MissionStage.ARCHITECTURE)
        return ResearchPackageApprovalResult(
            status="APPROVED", package=package, blocking_issue_ids=[], rework_groups=[]
        )

    async def _preflight(
        self, mission_id: str, points: list[FinalizedResearchPoint]
    ) -> ResearchPackageApprovalResult | None:
        blocking = [
            i.issue_id
            for i in await self._issues.list_issues(mission_id)
            if i.severity is IssueSeverity.MANDATORY and i.status in _BLOCKING
        ]
        open_requests = await CrossAgentRequestQueue(self._session).list_open_requests(mission_id)
        if blocking or open_requests:
            return _blocked([*blocking, *(f"request:{r.request_id}" for r in open_requests)])
        bad = {
            p.group_slug
            for p in points
            if p.status != "FINALIZED" or p.final_verifier_passed is not True
        }
        for p in points:
            if (
                await self._hub.read_artifact(mission_id, RESEARCH.value, p.hub_artifact_path)
                is None
            ):
                bad.add(p.group_slug)
        return _rework(sorted(bad)) if bad else None

    async def _integrate(
        self, mission_id: str, points: list[FinalizedResearchPoint]
    ) -> IntegrationOutput:
        task_id = f"research-integrate-{mission_id}"
        async with scoped_access(
            self._session,
            mission_id,
            role=AgentRole.MASTER,
            name="research-integrator",
            task_id=task_id,
        ) as access:
            notes = [
                note_of(await read_artifact(self._session, access, RESEARCH, p.hub_artifact_path))
                for p in points
            ]
            watch = await SharedWatchlistService(self._session).list_active_entries(mission_id)
            result = await launch_role(
                self._launcher,
                role="research-integrator",
                mode="research-integrate",
                mission_id=mission_id,
                task_id=task_id,
                instructions=_INTEGRATE_INSTRUCTIONS,
                objective=_INTEGRATE_INSTRUCTIONS,
                notes=notes,
                untrusted=[
                    UntrustedContentItem(
                        source_id=f"watchlist-{w.entry_id}",
                        content=w.warning_text,
                        origin=w.author_agent_id,
                    )
                    for w in watch
                ],
                schema=INTEGRATE_SCHEMA,
                output_model=IntegrationOutput,
            )
            output = IntegrationOutput.model_validate(result.structured_output)
            self._check_output(output, points)
        return output

    @staticmethod
    def _check_output(output: IntegrationOutput, points: list[FinalizedResearchPoint]) -> None:
        ids = {p.point_id for p in points}
        groups = {p.group_slug for p in points}
        if {e.point_id for e in output.library_index} != ids:
            raise IntegrationOutputError("library index must list exactly the finalized points")
        if {s.group_slug for s in output.summary_notes} != groups:
            raise IntegrationOutputError("exactly one summary note per research group is required")
        for note in output.summary_notes:
            if not set(note.evidence_point_ids) <= ids:
                raise IntegrationOutputError("summary note cites an unknown point id")

    async def _persist_outputs(
        self,
        mission_id: str,
        points: list[FinalizedResearchPoint],
        output: IntegrationOutput,
    ) -> list[str]:
        by_id = {p.point_id: p for p in points}
        async with scoped_access(
            self._session,
            mission_id,
            role=AgentRole.MASTER,
            name="research-integrator",
            task_id=f"research-persist-{mission_id}",
            write=[LIBRARY_INDEX_PATH],
        ) as access:
            await write_json(
                self._session,
                access,
                RESEARCH,
                LIBRARY_INDEX_PATH,
                {"entries": [e.model_dump(mode="json") for e in output.library_index]},
                "Research Library index",
            )
            summary_paths: list[str] = []
            for note in output.summary_notes:
                path = f"Research/{note.group_slug}"
                await access.require(AccessAction.WRITE, HubZone.SUMMARY_NOTES, path)
                text = f"{note.summary} [evidence: {', '.join(note.evidence_point_ids)}]"
                await SummaryNoteService(self._session).upsert_summary(
                    mission_id,
                    path,
                    SummaryNoteWrite(
                        summary=text[:MAX_SUMMARY_CHARS],
                        evidence_refs=[by_id[i].hub_artifact_path for i in note.evidence_point_ids],
                    ),
                    access.agent_id,
                )
                summary_paths.append(path)
            await write_json(
                self._session,
                access,
                HubZone.ACCESS_CONTROL_DECISIONS,
                DECISIONS_PATH,
                {
                    "technical_decisions": output.technical_decisions,
                    "unresolved_limitations": output.unresolved_limitations,
                },
                "Technical Decisions & Unresolved Items",
            )
            await log_completion(
                self._session,
                access,
                summary=f"Integrated {len(points)} points into 3 research artifacts",
                outputs=[LIBRARY_INDEX_PATH, *summary_paths, DECISIONS_PATH],
                outstanding=output.unresolved_limitations,
                next_step="master research stage approval",
            )
        return summary_paths

    async def _master_review(
        self, mission_id: str, charter: MissionCharter, groups: list[str]
    ) -> tuple[MasterApproval, str]:
        task_id = f"research-approval-{mission_id}"
        async with scoped_access(
            self._session, mission_id, role=AgentRole.MASTER, name="master", task_id=task_id
        ) as access:
            notes = [
                note_of(await read_artifact(self._session, access, RESEARCH, LIBRARY_INDEX_PATH)),
                note_of(
                    await read_artifact(
                        self._session, access, HubZone.ACCESS_CONTROL_DECISIONS, DECISIONS_PATH
                    )
                ),
            ]
            summaries = await SummaryNoteService(self._session).get_summaries(mission_id)
            notes += [
                AuthorizedNoteSlice(note_id=s.note_id, path=s.branch_path, content=s.summary)
                for s in summaries
                if s.branch_path.split("/")[-1] in groups
            ]
            result = await launch_role(
                self._launcher,
                role="master",
                mode="research-stage-review",
                mission_id=mission_id,
                task_id=task_id,
                instructions=_APPROVE_INSTRUCTIONS,
                objective=(
                    f"{_APPROVE_INSTRUCTIONS}\nMission objective: {charter.objective}\n"
                    f"Requirements: {'; '.join(charter.requirements)}\n"
                    f"Acceptance criteria: {'; '.join(charter.acceptance_criteria)}\n"
                    f"Research groups: {', '.join(groups)}"
                ),
                constraints=charter.constraints,
                notes=notes,
                schema=APPROVAL_SCHEMA,
                output_model=MasterApproval,
            )
            approval = MasterApproval.model_validate(result.structured_output)
            await log_completion(
                self._session,
                access,
                summary=f"Master research approval: approved={approval.approved}",
                outputs=[],
                outstanding=approval.rework_groups,
            )
        return approval, result.run_id

    async def _lock_package(
        self,
        mission_id: str,
        charter: MissionCharter,
        points: list[FinalizedResearchPoint],
        output: IntegrationOutput,
        summary_paths: list[str],
    ) -> ApprovedResearchPackage:
        latest = await self._hub.read_artifact(
            mission_id, HubZone.ACCESS_CONTROL_DECISIONS.value, PACKAGE_PATH
        )
        package = ApprovedResearchPackage(
            mission_id=mission_id,
            charter_version=charter.version,
            package_version=(latest.version if latest else 0) + 1,
            library_index_path=LIBRARY_INDEX_PATH,
            summary_notes_paths=summary_paths,
            technical_decisions_path=DECISIONS_PATH,
            unresolved_limitations=output.unresolved_limitations,
            finalized_point_ids=sorted(p.point_id for p in points),
        )
        async with scoped_access(
            self._session,
            mission_id,
            role=AgentRole.MASTER,
            name="master",
            task_id=f"research-lock-{mission_id}",
        ) as access:
            await write_json(
                self._session,
                access,
                HubZone.ACCESS_CONTROL_DECISIONS,
                PACKAGE_PATH,
                package,
                "Approved research package",
            )
            await log_completion(
                self._session,
                access,
                summary=f"Approved research package v{package.package_version} locked",
                outputs=[PACKAGE_PATH],
                next_step="architecture",
            )
        return package
