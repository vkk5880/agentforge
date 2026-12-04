"""Stages 06 and 07: point research, sequential verifier and challenger, bounded fixer loop."""

import json
from enum import StrEnum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts import AuthorizedNoteSlice, UntrustedContentItem
from backend.contracts.issues import IssueCreate, IssueSeverity, IssueType
from backend.contracts.permissions import AccessAction, AgentRole, HubZone, path_within
from backend.issue_hub import IssueHubRepository
from backend.knowledge_hub import (
    CapabilityACLEngine,
    CrossAgentRequestQueue,
    RequestAlreadyClaimedError,
    ResearchRequestCreate,
    ResearchRequestRecord,
    SharedWatchlistService,
    SummaryNoteService,
    WatchlistEntryCreate,
)
from backend.knowledge_hub.access_control import CapabilityGrantRow
from backend.mission_engine.controller import AgentLauncherProtocol
from backend.research_engine._common import (
    RESEARCH,
    ScopedAccess,
    charter_context,
    launch_role,
    log_completion,
    note_of,
    read_artifact,
    scoped_access,
    write_json,
)
from backend.research_engine.broad_researcher import RawSource
from backend.research_engine.research_splitter import ResearchPointSpec
from backend.research_engine.sanitizer import SanitizedEvidence, UntrustedContentSanitizer

POINT_SCHEMA = {
    "findings": "string",
    "recommendation": "string",
    "sources": "array",
}
VERIFY_SCHEMA = {"passed": "boolean", "defect_notes": "array"}
CHALLENGE_SCHEMA = {
    "disposition": "string",
    "better_alternatives": "array",
    "overlooked_risks": "array",
    "justification": "string",
}
_RESEARCH_INSTRUCTIONS = (
    "Research exactly one point. Answer its question with cited sources and a recommendation. "
    "Report cross-cutting discoveries as watchlist candidates or cross requests."
)
_VERIFY_INSTRUCTIONS = (
    "Verify the saved point research against the point question and success criteria: evidence "
    "reliability, claim support and completeness. Never edit it."
)
_CHALLENGE_INSTRUCTIONS = (
    "Challenge the saved point research: look for credible better alternatives, reliability "
    "trade-offs and overlooked risks. Answer NO_MATERIAL_IMPROVEMENT with a justification when "
    "none exist."
)
_FIX_INSTRUCTIONS = (
    "Repair the point research using only the structured feedback. Return the corrected findings."
)


class BranchGrantError(PermissionError):
    pass


class ChallengerDisposition(StrEnum):
    NO_MATERIAL_IMPROVEMENT = "NO_MATERIAL_IMPROVEMENT"
    IMPROVEMENT_REQUIRED = "IMPROVEMENT_REQUIRED"


class ChallengerAssessment(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    disposition: ChallengerDisposition
    better_alternatives: list[str] = Field(default_factory=list)
    overlooked_risks: list[str] = Field(default_factory=list)
    justification: str = ""

    @model_validator(mode="after")
    def _reasoned(self) -> Self:
        if not self.justification.strip():
            raise ValueError("a challenger disposition needs a written justification")
        improvement = self.disposition is ChallengerDisposition.IMPROVEMENT_REQUIRED
        if improvement and not (self.better_alternatives or self.overlooked_risks):
            raise ValueError("IMPROVEMENT_REQUIRED must name an alternative or a risk")
        return self


class WatchlistCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    domain_tag: str = Field(min_length=1, max_length=128)
    warning_text: str = Field(min_length=1)


class CrossRequestCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    finding: str = Field(min_length=1)
    suggested_destination: str = Field(min_length=1)


class PointResearchOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    findings: str = Field(min_length=1)
    recommendation: str = Field(min_length=1)
    sources: list[RawSource] = Field(min_length=1)
    watchlist_candidates: list[WatchlistCandidate] = Field(default_factory=list)
    cross_requests: list[CrossRequestCandidate] = Field(default_factory=list)
    change_summary: str = ""


class PointVerifyOutput(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    passed: bool
    defect_notes: list[str] = Field(default_factory=list)
    summary: str = ""


class PointResearchArtifact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    point_id: str
    group_slug: str
    status: Literal["DRAFT", "REPAIRED", "FINALIZED"]
    findings: str
    recommendation: str
    sanitized_sources: list[SanitizedEvidence]
    claimed_request_ids: list[str]
    hub_artifact_path: str


class FinalizedResearchPoint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    point_id: str
    group_slug: str
    status: Literal["FINALIZED", "ESCALATED"]
    hub_artifact_path: str
    verifier_passed: bool
    challenger_disposition: str
    final_verifier_passed: bool
    repair_rounds_used: int
    escalated_issue_id: str | None


class PointChallengerLoop:
    def __init__(
        self,
        session: AsyncSession,
        launcher: AgentLauncherProtocol,
        sanitizer: UntrustedContentSanitizer | None = None,
    ) -> None:
        self._session = session
        self._launcher = launcher
        self._sanitizer = sanitizer or UntrustedContentSanitizer()
        self._queue = CrossAgentRequestQueue(session)
        self._issues = IssueHubRepository(session)

    async def read_branch_note(self, mission_id: str, branch_grant_id: str, path: str) -> str:
        """Read a Research Library note under a branch grant; sibling branches are denied."""
        row = await self._grant(mission_id, branch_grant_id)
        access = self._access(row)
        return (await read_artifact(self._session, access, RESEARCH, path)).content

    async def challenge_point(
        self, mission_id: str, point: ResearchPointSpec, artifact_hub_path: str
    ) -> ChallengerAssessment:
        task_id = f"challenge-{point.point_id}"
        async with scoped_access(
            self._session,
            mission_id,
            role=AgentRole.CHALLENGER,
            name="challenger",
            task_id=task_id,
            read=[artifact_hub_path],
        ) as access:
            artifact = await read_artifact(self._session, access, RESEARCH, artifact_hub_path)
            result = await launch_role(
                self._launcher,
                role="challenger",
                mode="point-challenge",
                mission_id=mission_id,
                task_id=task_id,
                instructions=_CHALLENGE_INSTRUCTIONS,
                objective=f"{_CHALLENGE_INSTRUCTIONS}\nPoint: {point.model_dump_json()}",
                notes=[note_of(artifact)],
                schema=CHALLENGE_SCHEMA,
                output_model=ChallengerAssessment,
            )
            assessment = ChallengerAssessment.model_validate(result.structured_output)
            await log_completion(
                self._session,
                access,
                summary=f"Challenger on {point.point_id}: {assessment.disposition.value}",
                outputs=[],
            )
        return assessment

    async def execute_and_finalize_point(
        self,
        mission_id: str,
        point: ResearchPointSpec,
        branch_grant_id: str,
        max_repair_rounds: int = 2,
    ) -> FinalizedResearchPoint:
        if max_repair_rounds < 0:
            raise ValueError("max_repair_rounds must not be negative")
        row = await self._grant(mission_id, branch_grant_id, point)
        access = self._access(row)
        claimed = await self._claim_requests(mission_id, point)
        artifact = await self._research(mission_id, point, access, claimed)
        path = artifact.hub_artifact_path

        verdict = await self._verify(mission_id, point, path, "point-verify")
        assessment = await self.challenge_point(mission_id, point, path)
        verifier_passed = verdict.passed
        needs_fix = (not verdict.passed) or (
            assessment.disposition is ChallengerDisposition.IMPROVEMENT_REQUIRED
        )
        final_passed = verdict.passed
        feedback = self._feedback(verdict, assessment)
        repairs = 0
        while needs_fix:
            if repairs >= max_repair_rounds:
                return await self._escalate(
                    mission_id, point, path, verifier_passed, assessment, repairs, feedback
                )
            artifact = await self._repair(mission_id, point, access, artifact, feedback)
            repairs += 1
            final = await self._verify(mission_id, point, path, "point-final-verify")
            final_passed = final.passed
            needs_fix = not final.passed
            feedback = {"verifier_defects": final.defect_notes, "challenger": {}}

        await write_json(
            self._session,
            access,
            RESEARCH,
            path,
            artifact.model_copy(update={"status": "FINALIZED"}),
            f"Point {point.point_id}",
        )
        for request in claimed:
            await self._queue.complete_request(
                mission_id, request.request_id, f"point-{point.point_id}", path
            )
        await log_completion(
            self._session,
            access,
            summary=f"Point {point.point_id} finalized after {repairs} repair rounds",
            outputs=[path],
        )
        return FinalizedResearchPoint(
            point_id=point.point_id,
            group_slug=point.group_slug,
            status="FINALIZED",
            hub_artifact_path=path,
            verifier_passed=verifier_passed,
            challenger_disposition=assessment.disposition.value,
            final_verifier_passed=final_passed,
            repair_rounds_used=repairs,
            escalated_issue_id=None,
        )

    # ----- stage 06: research -----

    async def _grant(
        self, mission_id: str, grant_id: str, point: ResearchPointSpec | None = None
    ) -> CapabilityGrantRow:
        row = await self._session.scalar(
            select(CapabilityGrantRow).where(CapabilityGrantRow.grant_id == grant_id)
        )
        if row is None or row.mission_id != mission_id or row.revoked:
            raise BranchGrantError("branch grant is unknown, foreign or revoked")
        if point is not None:
            target = f"Research/{point.group_slug}/{point.point_id}.json"
            if not any(path_within(target, p) for p in row.write_prefixes):
                raise BranchGrantError(f"grant does not cover {target}")
        return row

    def _access(self, row: CapabilityGrantRow) -> ScopedAccess:
        return ScopedAccess(
            CapabilityACLEngine(self._session),
            row.mission_id,
            row.agent_id,
            row.agent_run_id,
            row.task_id,
            AgentRole.RESEARCH_WORKER,
            row.grant_id,
        )

    async def _claim_requests(
        self, mission_id: str, point: ResearchPointSpec
    ) -> list[ResearchRequestRecord]:
        claimed: list[ResearchRequestRecord] = []
        open_requests = await self._queue.list_open_requests(
            mission_id, f"Research/{point.group_slug}"
        )
        for request in open_requests:
            try:
                claimed.append(
                    await self._queue.claim_request(
                        mission_id,
                        request.request_id,
                        f"point-{point.point_id}",
                        f"point-{point.point_id}",
                    )
                )
            except RequestAlreadyClaimedError:
                continue
        return claimed

    async def _research(
        self,
        mission_id: str,
        point: ResearchPointSpec,
        access: ScopedAccess,
        claimed: list[ResearchRequestRecord],
    ) -> PointResearchArtifact:
        branch = f"Research/{point.group_slug}"
        await access.require(AccessAction.READ, HubZone.SUMMARY_NOTES, branch)
        notes = [
            AuthorizedNoteSlice(note_id=n.note_id, path=n.branch_path, content=n.summary)
            for n in await SummaryNoteService(self._session).get_summaries(mission_id, branch)
        ]
        constraints, _ = await charter_context(self._session, mission_id)
        result = await launch_role(
            self._launcher,
            role="researcher",
            mode="point-research",
            mission_id=mission_id,
            task_id=f"point-{point.point_id}",
            instructions=_RESEARCH_INSTRUCTIONS,
            objective=f"{_RESEARCH_INSTRUCTIONS}\nPoint: {point.model_dump_json()}",
            constraints=constraints,
            notes=notes,
            untrusted=[
                UntrustedContentItem(
                    source_id=f"request-{r.request_id}", content=r.finding, origin=r.source_agent_id
                )
                for r in claimed
            ],
            schema=POINT_SCHEMA,
            output_model=PointResearchOutput,
        )
        output = PointResearchOutput.model_validate(result.structured_output)
        artifact = await self._store(mission_id, point, access, output, "DRAFT", claimed)
        await self._publish_discoveries(mission_id, point, access, output)
        return artifact

    async def _store(
        self,
        mission_id: str,
        point: ResearchPointSpec,
        access: ScopedAccess,
        output: PointResearchOutput,
        status: Literal["DRAFT", "REPAIRED"],
        claimed: list[ResearchRequestRecord],
    ) -> PointResearchArtifact:
        path = f"Research/{point.group_slug}/{point.point_id}.json"
        artifact = PointResearchArtifact(
            point_id=point.point_id,
            group_slug=point.group_slug,
            status=status,
            findings=output.findings,
            recommendation=output.recommendation,
            sanitized_sources=[
                self._sanitizer.sanitize(s.excerpt, s.source_uri) for s in output.sources
            ],
            claimed_request_ids=[r.request_id for r in claimed],
            hub_artifact_path=path,
        )
        await write_json(self._session, access, RESEARCH, path, artifact, f"Point {point.point_id}")
        return artifact

    async def _publish_discoveries(
        self,
        mission_id: str,
        point: ResearchPointSpec,
        access: ScopedAccess,
        output: PointResearchOutput,
    ) -> None:
        source = f"point-{point.point_id}"
        for candidate in output.watchlist_candidates:
            await access.require(AccessAction.WRITE, HubZone.SHARED_WATCHLIST, "watchlist")
            text = self._sanitizer.sanitize(candidate.warning_text, source, max_chars=1500)
            await SharedWatchlistService(self._session).submit_entry(
                mission_id,
                WatchlistEntryCreate(
                    domain_tag=candidate.domain_tag,
                    warning_text=text.safe_excerpt,
                    evidence_refs=[f"Research/{point.group_slug}/{point.point_id}.json"],
                ),
                access.agent_id,
            )
        for cross in output.cross_requests:
            await access.require(AccessAction.WRITE, HubZone.CROSS_AGENT_REQUESTS, "requests")
            text = self._sanitizer.sanitize(cross.finding, source, max_chars=3500)
            await self._queue.enqueue_request(
                mission_id,
                ResearchRequestCreate(
                    finding=text.safe_excerpt, suggested_destination=cross.suggested_destination
                ),
                access.agent_id,
            )

    # ----- stage 07: review and repair -----

    async def _verify(
        self, mission_id: str, point: ResearchPointSpec, path: str, mode: str
    ) -> PointVerifyOutput:
        task_id = f"{mode}-{point.point_id}"
        async with scoped_access(
            self._session,
            mission_id,
            role=AgentRole.VERIFIER,
            name="point-verifier",
            task_id=task_id,
            read=[path],
        ) as access:
            artifact = await read_artifact(self._session, access, RESEARCH, path)
            result = await launch_role(
                self._launcher,
                role="research-verifier",
                mode=mode,
                mission_id=mission_id,
                task_id=task_id,
                instructions=_VERIFY_INSTRUCTIONS,
                objective=f"{_VERIFY_INSTRUCTIONS}\nPoint: {point.model_dump_json()}",
                notes=[note_of(artifact)],
                schema=VERIFY_SCHEMA,
                output_model=PointVerifyOutput,
            )
            verdict = PointVerifyOutput.model_validate(result.structured_output)
            await log_completion(
                self._session,
                access,
                summary=f"{mode} {point.point_id}: passed={verdict.passed}",
                outputs=[],
                outstanding=verdict.defect_notes,
            )
        return verdict

    @staticmethod
    def _feedback(
        verdict: PointVerifyOutput, assessment: ChallengerAssessment
    ) -> dict[str, object]:
        return {
            "verifier_defects": verdict.defect_notes,
            "challenger": {
                "disposition": assessment.disposition.value,
                "better_alternatives": assessment.better_alternatives,
                "overlooked_risks": assessment.overlooked_risks,
                "justification": assessment.justification,
            },
        }

    async def _repair(
        self,
        mission_id: str,
        point: ResearchPointSpec,
        branch_access: ScopedAccess,
        artifact: PointResearchArtifact,
        feedback: dict[str, object],
    ) -> PointResearchArtifact:
        task_id = f"point-fix-{point.point_id}"
        async with scoped_access(
            self._session,
            mission_id,
            role=AgentRole.RESEARCH_WORKER,
            name="research-fixer",
            task_id=task_id,
            read=[artifact.hub_artifact_path],
        ) as access:
            stored = await read_artifact(
                self._session, access, RESEARCH, artifact.hub_artifact_path
            )
            result = await launch_role(
                self._launcher,
                role="research-fixer",
                mode="point-fix",
                mission_id=mission_id,
                task_id=task_id,
                instructions=_FIX_INSTRUCTIONS,
                objective=(
                    f"{_FIX_INSTRUCTIONS}\nPoint: {point.model_dump_json()}\n"
                    f"Feedback: {json.dumps(feedback, sort_keys=True)}"
                ),
                notes=[note_of(stored)],
                schema=POINT_SCHEMA,
                output_model=PointResearchOutput,
            )
            output = PointResearchOutput.model_validate(result.structured_output)
            await log_completion(
                self._session,
                access,
                summary=f"Research fixer repaired {point.point_id}",
                outputs=[],
            )
        return await self._store(mission_id, point, branch_access, output, "REPAIRED", [])

    async def _escalate(
        self,
        mission_id: str,
        point: ResearchPointSpec,
        path: str,
        verifier_passed: bool,
        assessment: ChallengerAssessment,
        repairs: int,
        feedback: dict[str, object],
    ) -> FinalizedResearchPoint:
        issue = await self._issues.open_issue(
            mission_id,
            IssueCreate(
                issue_type=IssueType.UNSUPPORTED_CLAIM,
                severity=IssueSeverity.MANDATORY,
                title=f"Point {point.point_id} could not be finalized",
                description=(
                    f"After {repairs} repair rounds the point still fails review. "
                    f"Feedback: {json.dumps(feedback, sort_keys=True)}"
                )[:8000],
                evidence_refs=[path],
                affected_task_id=f"point-{point.point_id}",
                recommended_action="Assign a research specialist to resolve the point.",
            ),
            opened_by_agent_id="point-challenger-loop",
            opened_by_run_id=f"point-{point.point_id}",
            opened_by_role="VERIFIER",
        )
        return FinalizedResearchPoint(
            point_id=point.point_id,
            group_slug=point.group_slug,
            status="ESCALATED",
            hub_artifact_path=path,
            verifier_passed=verifier_passed,
            challenger_disposition=assessment.disposition.value,
            final_verifier_passed=False,
            repair_rounds_used=repairs,
            escalated_issue_id=issue.issue_id,
        )
