"""Stages 03 and 04: Master coverage review and independent verification of broad research."""

import json
from enum import StrEnum
from typing import Protocol, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts import MissionCharter
from backend.contracts.issues import IssueCreate, IssueSeverity, IssueType
from backend.contracts.permissions import AccessAction, AgentRole, HubZone
from backend.issue_hub import IssueHubRepository
from backend.knowledge_hub import SharedWatchlistService, WatchlistEntryCreate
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
from backend.research_engine.broad_researcher import BROAD_PREFIX, BroadResearchReport
from backend.settings_engine.provider import RoleSettingsReader

VERIFIER_ROLE = "research-verifier"

VERIFIED_REPORT_PATH = f"{BROAD_PREFIX}/verified_report.json"
REVIEW_SCHEMA = {
    "ready_for_verifier": "boolean",
    "missing_areas": "array",
    "unsupported_assumptions": "array",
    "rationale": "string",
}
VERDICT_SCHEMA = {"verdict": "string", "warnings": "array", "unresolved_topics": "array"}
_REVIEW_INSTRUCTIONS = (
    "Review the saved broad research against the Mission Charter. Check objective alignment, "
    "name missing domains and unsupported assumptions, and say whether it is ready for formal "
    "verification. Do not rewrite the research."
)
_VERIFY_INSTRUCTIONS = (
    "Verify the saved research report against the charter acceptance criteria. Return PASS, "
    "PASS_WITH_WARNINGS or RESEARCH_REQUIRED. Never edit the report."
)


class ResearchVerdict(StrEnum):
    PASS = "PASS"
    PASS_WITH_WARNINGS = "PASS_WITH_WARNINGS"
    RESEARCH_REQUIRED = "RESEARCH_REQUIRED"


class MasterResearchReview(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    ready_for_verifier: bool
    missing_areas: list[str] = Field(default_factory=list)
    unsupported_assumptions: list[str] = Field(default_factory=list)
    rationale: str = ""


class VerifierOutput(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    verdict: ResearchVerdict
    warnings: list[str] = Field(default_factory=list)
    unresolved_topics: list[str] = Field(default_factory=list)
    summary: str = ""

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.verdict is ResearchVerdict.PASS_WITH_WARNINGS and not self.warnings:
            raise ValueError("PASS_WITH_WARNINGS requires at least one warning")
        if self.verdict is ResearchVerdict.RESEARCH_REQUIRED and not self.unresolved_topics:
            raise ValueError("RESEARCH_REQUIRED requires unresolved_topics")
        return self


class ResearchVerificationResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    verdict: ResearchVerdict
    verified_report_path: str
    warnings: list[str]
    unresolved_topics: list[str]
    rounds_used: int
    escalated_issue_id: str | None


class TargetedResearchRunner(Protocol):
    async def run_targeted_research(
        self,
        mission_id: str,
        charter: MissionCharter,
        unresolved_topics: list[str],
        base_report_path: str,
    ) -> BroadResearchReport: ...


class ResearchVerifierService:
    def __init__(
        self,
        session: AsyncSession,
        launcher: AgentLauncherProtocol,
        researcher: TargetedResearchRunner,
        settings_reader: RoleSettingsReader | None = None,
    ) -> None:
        self._settings = settings_reader
        self._session = session
        self._launcher = launcher
        self._researcher = researcher
        self._issues = IssueHubRepository(session)

    async def run_master_review(
        self, mission_id: str, charter: MissionCharter, report_hub_path: str
    ) -> MasterResearchReview:
        task_id = f"master-research-review-{mission_id}"
        async with scoped_access(
            self._session, mission_id, role=AgentRole.MASTER, name="master", task_id=task_id
        ) as access:
            report = await read_artifact(self._session, access, RESEARCH, report_hub_path)
            result = await launch_role(
                self._launcher,
                role="master",
                mode="research-master-review",
                mission_id=mission_id,
                task_id=task_id,
                instructions=_REVIEW_INSTRUCTIONS,
                objective=f"{_REVIEW_INSTRUCTIONS}\nMission objective: {charter.objective}",
                constraints=charter.constraints,
                notes=[note_of(report)],
                schema=REVIEW_SCHEMA,
                output_model=MasterResearchReview,
            )
            review = MasterResearchReview.model_validate(result.structured_output)
            await log_completion(
                self._session,
                access,
                summary=f"Master research review ready={review.ready_for_verifier}",
                outputs=[],
                outstanding=review.missing_areas,
            )
        return review

    async def verify_broad_research(
        self,
        mission_id: str,
        charter: MissionCharter,
        report_hub_path: str,
        max_rounds: int | None = None,
    ) -> ResearchVerificationResult:
        if max_rounds is None:
            max_rounds = 2
            if self._settings is not None:
                max_rounds = (await self._settings.effective(VERIFIER_ROLE)).max_challenge_rounds
        if max_rounds < 1:
            raise ValueError("max_rounds must be at least 1")
        rounds_used = 0
        while True:
            rounds_used += 1
            review = await self.run_master_review(mission_id, charter, report_hub_path)
            if review.ready_for_verifier and not review.missing_areas:
                outcome = await self._verify_once(mission_id, charter, report_hub_path, rounds_used)
            else:
                gaps = review.missing_areas or [review.rationale or "master review not ready"]
                outcome = VerifierOutput(
                    verdict=ResearchVerdict.RESEARCH_REQUIRED, unresolved_topics=gaps
                )
            if outcome.verdict is not ResearchVerdict.RESEARCH_REQUIRED:
                return await self._accept(mission_id, report_hub_path, outcome, rounds_used)
            if rounds_used >= max_rounds:
                issue_id = await self._escalate(mission_id, report_hub_path, outcome, rounds_used)
                return ResearchVerificationResult(
                    verdict=ResearchVerdict.RESEARCH_REQUIRED,
                    verified_report_path=report_hub_path,
                    warnings=outcome.warnings,
                    unresolved_topics=outcome.unresolved_topics,
                    rounds_used=rounds_used,
                    escalated_issue_id=issue_id,
                )
            updated = await self._researcher.run_targeted_research(
                mission_id, charter, outcome.unresolved_topics, report_hub_path
            )
            report_hub_path = updated.hub_note_path

    async def _verify_once(
        self, mission_id: str, charter: MissionCharter, report_path: str, round_no: int
    ) -> VerifierOutput:
        task_id = f"research-verify-{mission_id}-r{round_no}"
        async with scoped_access(
            self._session,
            mission_id,
            role=AgentRole.VERIFIER,
            name="research-verifier",
            task_id=task_id,
            read=[report_path],
        ) as access:
            report = await read_artifact(self._session, access, RESEARCH, report_path)
            result = await launch_role(
                self._launcher,
                role="research-verifier",
                mode="broad-verify",
                mission_id=mission_id,
                task_id=task_id,
                instructions=_VERIFY_INSTRUCTIONS,
                objective=(
                    f"{_VERIFY_INSTRUCTIONS}\nAcceptance criteria: "
                    + "; ".join(charter.acceptance_criteria)
                ),
                notes=[note_of(report)],
                schema=VERDICT_SCHEMA,
                output_model=VerifierOutput,
            )
            outcome = VerifierOutput.model_validate(result.structured_output)
            await log_completion(
                self._session,
                access,
                summary=f"Research verifier round {round_no}: {outcome.verdict.value}",
                outputs=[],
                outstanding=outcome.unresolved_topics,
            )
        return outcome

    async def _accept(
        self,
        mission_id: str,
        report_path: str,
        outcome: VerifierOutput,
        rounds_used: int,
    ) -> ResearchVerificationResult:
        task_id = f"research-accept-{mission_id}"
        async with scoped_access(
            self._session,
            mission_id,
            role=AgentRole.MASTER,
            name="research-gate",
            task_id=task_id,
            read=[report_path],
            write=[VERIFIED_REPORT_PATH],
        ) as access:
            source = await read_artifact(self._session, access, RESEARCH, report_path)
            payload = {
                "source_report_path": report_path,
                "source_report_sha256": source.sha256_digest,
                "verdict": outcome.verdict.value,
                "warnings": outcome.warnings,
                "report": json.loads(source.content),
            }
            await write_json(self._session, access, RESEARCH, VERIFIED_REPORT_PATH, payload)
            watchlist = SharedWatchlistService(self._session)
            for warning in outcome.warnings:
                await access.require(AccessAction.WRITE, HubZone.SHARED_WATCHLIST, "watchlist")
                await watchlist.submit_entry(
                    mission_id,
                    WatchlistEntryCreate(
                        domain_tag="broad-research-warning",
                        warning_text=warning[:2000] or "warning",
                        evidence_refs=[VERIFIED_REPORT_PATH],
                    ),
                    access.agent_id,
                )
            await log_completion(
                self._session,
                access,
                summary=f"Broad research accepted as {outcome.verdict.value}",
                outputs=[VERIFIED_REPORT_PATH],
                outstanding=outcome.warnings,
                next_step="recursive research split",
            )
        return ResearchVerificationResult(
            verdict=outcome.verdict,
            verified_report_path=VERIFIED_REPORT_PATH,
            warnings=outcome.warnings,
            unresolved_topics=[],
            rounds_used=rounds_used,
            escalated_issue_id=None,
        )

    async def _escalate(
        self, mission_id: str, report_path: str, outcome: VerifierOutput, rounds_used: int
    ) -> str:
        issue = await self._issues.open_issue(
            mission_id,
            IssueCreate(
                issue_type=IssueType.RESEARCH_GAP,
                severity=IssueSeverity.MANDATORY,
                title="Broad research still incomplete after bounded re-research",
                description=(
                    f"After {rounds_used} verification rounds these topics remain unresolved: "
                    + "; ".join(outcome.unresolved_topics)
                )[:8000],
                evidence_refs=[report_path],
                recommended_action="Assign a research specialist to close the listed gaps.",
            ),
            opened_by_agent_id="research-verifier-service",
            opened_by_run_id=f"research-verify-{mission_id}",
            opened_by_role="VERIFIER",
        )
        return issue.issue_id
