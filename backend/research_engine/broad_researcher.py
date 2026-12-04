"""Stage 02: one fresh broad researcher run, sanitized evidence, and a Hub-persisted report."""

from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts import AuthorizedNoteSlice, MissionCharter
from backend.contracts.permissions import AgentRole
from backend.mission_engine.controller import AgentLauncherProtocol
from backend.research_engine._common import (
    RESEARCH,
    launch_role,
    log_completion,
    note_of,
    read_artifact,
    reject_implementation_decisions,
    scoped_access,
    write_json,
)
from backend.research_engine.sanitizer import SanitizedEvidence, UntrustedContentSanitizer

BROAD_PREFIX = "Research/Broad"
BROAD_REPORT_PATH = f"{BROAD_PREFIX}/initial_report.json"
BROAD_SCHEMA = {
    "overview": "string",
    "major_domains": "array",
    "sources": "array",
    "unknowns": "array",
    "recommended_groups": "array",
}
_INSTRUCTIONS = (
    "Survey the mission domain broadly. Report an overview, the major domains, cited sources "
    "(source_uri and excerpt), unknowns and recommended research groups. Do not choose "
    "architecture, schemas or code."
)


class RawSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_uri: str = Field(min_length=1)
    excerpt: str


class BroadResearchOutput(BaseModel):
    """Worker output. `extra=forbid` rejects any implementation-decision field."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    overview: str = Field(min_length=1)
    major_domains: list[str] = Field(min_length=1)
    sources: list[RawSource] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)
    recommended_groups: list[str] = Field(default_factory=list)


class BroadResearchReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mission_id: str
    report_id: str
    hub_note_path: str
    overview: str
    major_domains: list[str]
    sanitized_sources: list[SanitizedEvidence]
    unknowns: list[str]
    recommended_groups: list[str]


class BroadResearchService:
    def __init__(
        self,
        session: AsyncSession,
        launcher: AgentLauncherProtocol,
        sanitizer: UntrustedContentSanitizer | None = None,
    ) -> None:
        self._session = session
        self._launcher = launcher
        self._sanitizer = sanitizer or UntrustedContentSanitizer()

    async def run_broad_research(
        self, mission_id: str, charter: MissionCharter
    ) -> BroadResearchReport:
        task_id = f"broad-research-{mission_id}"
        async with scoped_access(
            self._session,
            mission_id,
            role=AgentRole.RESEARCH_WORKER,
            name="researcher",
            task_id=task_id,
            read=[BROAD_PREFIX],
            write=[BROAD_PREFIX],
        ) as access:
            result = await launch_role(
                self._launcher,
                role="researcher",
                mode="broad-research",
                mission_id=mission_id,
                task_id=task_id,
                instructions=_INSTRUCTIONS,
                objective=(f"{charter.objective}\nRequirements: {'; '.join(charter.requirements)}"),
                constraints=charter.constraints,
                schema=BROAD_SCHEMA,
                output_model=BroadResearchOutput,
            )
            output = BroadResearchOutput.model_validate(result.structured_output)
            reject_implementation_decisions(output.overview, *output.major_domains)
            report = self._report(mission_id, output, BROAD_REPORT_PATH, output.sources)
            await write_json(self._session, access, RESEARCH, BROAD_REPORT_PATH, report, "Broad")
            await log_completion(
                self._session,
                access,
                summary=f"Broad research finished: {len(report.sanitized_sources)} sources",
                outputs=[BROAD_REPORT_PATH],
                outstanding=list(output.unknowns),
                next_step="master review and independent verification",
            )
        return report

    async def run_targeted_research(
        self,
        mission_id: str,
        charter: MissionCharter,
        unresolved_topics: list[str],
        base_report_path: str,
    ) -> BroadResearchReport:
        """A fresh researcher scoped only to the flagged gaps; findings merge into a new version."""
        task_id = f"targeted-research-{uuid4().hex[:12]}"
        async with scoped_access(
            self._session,
            mission_id,
            role=AgentRole.RESEARCH_WORKER,
            name="researcher",
            task_id=task_id,
            read=[base_report_path],
            write=[BROAD_PREFIX],
        ) as access:
            base = await read_artifact(self._session, access, RESEARCH, base_report_path)
            previous = BroadResearchReport.model_validate_json(base.content)
            notes: list[AuthorizedNoteSlice] = [note_of(base)]
            result = await launch_role(
                self._launcher,
                role="researcher",
                mode="targeted-research",
                mission_id=mission_id,
                task_id=task_id,
                instructions=_INSTRUCTIONS,
                objective=(
                    f"Research only these gaps for the mission '{charter.objective}': "
                    + "; ".join(unresolved_topics)
                ),
                constraints=charter.constraints,
                notes=notes,
                schema=BROAD_SCHEMA,
                output_model=BroadResearchOutput,
            )
            output = BroadResearchOutput.model_validate(result.structured_output)
            reject_implementation_decisions(output.overview, *output.major_domains)
            fresh = self._report(mission_id, output, base_report_path, output.sources)
            merged = previous.model_copy(
                update={
                    "report_id": uuid4().hex,
                    "overview": f"{previous.overview}\n{fresh.overview}",
                    "major_domains": list(
                        dict.fromkeys([*previous.major_domains, *output.major_domains])
                    ),
                    "sanitized_sources": [*previous.sanitized_sources, *fresh.sanitized_sources],
                    "unknowns": list(dict.fromkeys(output.unknowns)),
                    "recommended_groups": list(
                        dict.fromkeys([*previous.recommended_groups, *output.recommended_groups])
                    ),
                }
            )
            await write_json(self._session, access, RESEARCH, base_report_path, merged, "Broad")
            await log_completion(
                self._session,
                access,
                summary=f"Targeted research on {len(unresolved_topics)} gaps",
                outputs=[base_report_path],
            )
        return merged

    def _report(
        self, mission_id: str, output: BroadResearchOutput, path: str, sources: list[RawSource]
    ) -> BroadResearchReport:
        return BroadResearchReport(
            mission_id=mission_id,
            report_id=uuid4().hex,
            hub_note_path=path,
            overview=output.overview,
            major_domains=output.major_domains,
            sanitized_sources=[self._sanitizer.sanitize(s.excerpt, s.source_uri) for s in sources],
            unknowns=output.unknowns,
            recommended_groups=output.recommended_groups,
        )
