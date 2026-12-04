"""Plan quality loop: fresh draft, independent verification, challenger hardening, scoped repair."""

from datetime import datetime
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Integer, String, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from backend.architect.architect_engine import ArchitectAuthorityService
from backend.architect.change_control import ReplanDirective
from backend.contracts import AuthorizedNoteSlice
from backend.contracts.architecture import ArchitectureLockRecord, ArchitectureNotLockedError
from backend.contracts.issues import IssueCreate, IssueSeverity, IssueType
from backend.contracts.mission import NonBlank
from backend.contracts.permissions import normalize_branch_path, path_within
from backend.db.models import Base, UTCDateTime, utcnow
from backend.issue_hub import IssueHubRepository
from backend.mission_engine.controller import AgentLauncherProtocol
from backend.orchestration._common import log_outcome
from backend.research_engine._common import charter_context, clamp, launch_role
from backend.research_engine.point_challenger_loop import (
    ChallengerAssessment,
    ChallengerDisposition,
)
from backend.settings_engine.provider import RoleSettingsReader

PLANNER_ROLE = "implementation-planner"
PLAN_SCHEMA = {"sections": "array"}
VERIFY_SCHEMA = {"passed": "boolean", "defects": "array", "uncovered_domains": "array"}
CHALLENGE_SCHEMA = {
    "disposition": "string",
    "better_alternatives": "array",
    "overlooked_risks": "array",
    "justification": "string",
}
DRAFT_INSTRUCTIONS = (
    "Write an implementation plan with exactly one section per architecture module, covering "
    "owned directories, milestones, integration seams and measurable acceptance gates."
)
FIX_INSTRUCTIONS = (
    "Repair only the listed defects in the sections you are given and return corrected "
    "sections for those modules only."
)
IMPROVE_INSTRUCTIONS = (
    "Incorporate the challenger improvements into the plan without adding modules and without "
    "expanding the mission charter scope. Return the full section list."
)
VERIFY_INSTRUCTIONS = (
    "Audit the implementation plan against the locked architecture and the mission charter. "
    "Report modules without a section, boundary breaches, missing integration seams and "
    "unmeasurable acceptance gates. Never edit the plan."
)
CHALLENGE_INSTRUCTIONS = (
    "Challenge the verified implementation plan: look for missing idempotency, migration "
    "rollback, failure handling and better sequencing, without widening the mission scope."
)


class PlanFixScopeError(Exception):
    """A planner session returned sections outside the scope it was given."""


class ImplementationPlanSection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    section_id: NonBlank
    module: NonBlank
    title: NonBlank
    owned_directories: list[NonBlank] = Field(min_length=1)
    milestones: list[NonBlank] = Field(min_length=1)
    integration_seams: list[str] = Field(default_factory=list)
    acceptance_gates: list[NonBlank] = Field(min_length=1)


class ImplementationPlanDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    sections: list[ImplementationPlanSection] = Field(min_length=1)


class PlanDefect(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    module: str | None = None
    detail: str
    source: Literal["DETERMINISTIC", "AI"]


class PlanVerificationReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    defects: list[PlanDefect]
    checked_modules: list[str]


class VerifiedImplementationPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    plan_id: str
    mission_id: str
    arch_version: int
    sections: list[ImplementationPlanSection]
    verification_report: PlanVerificationReport
    challenger_improvements_applied: list[str]
    attempt_count: int
    status: Literal["VERIFIED", "ESCALATED"]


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


class ImplementationPlanRow(Base):
    __tablename__ = "implementation_plans"

    plan_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    mission_id: Mapped[str] = mapped_column(String(64), index=True)
    arch_version: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))
    attempt_count: Mapped[int] = mapped_column(Integer)
    plan_json: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


def check_plan(
    lock: ArchitectureLockRecord, sections: list[ImplementationPlanSection]
) -> list[PlanDefect]:
    """Deterministic structural checks that never need an AI opinion."""
    defects: list[PlanDefect] = []
    modules = {m.name: m for m in lock.spec.modules}
    covered = {s.module for s in sections}
    for name in modules:
        if name not in covered:
            defects.append(
                PlanDefect(
                    code="MISSING_MODULE",
                    module=name,
                    detail=f"module {name} has no plan section",
                    source="DETERMINISTIC",
                )
            )
    seen: set[str] = set()
    for section in sections:
        if section.section_id in seen:
            defects.append(
                PlanDefect(
                    code="DUPLICATE_SECTION",
                    module=section.module,
                    detail=f"section id {section.section_id} is used twice",
                    source="DETERMINISTIC",
                )
            )
        seen.add(section.section_id)
        module = modules.get(section.module)
        if module is None:
            defects.append(
                PlanDefect(
                    code="UNKNOWN_MODULE",
                    module=section.module,
                    detail=f"section {section.section_id} targets unknown module",
                    source="DETERMINISTIC",
                )
            )
            continue
        allowed = [_norm(p) for p in module.owned_paths]
        for directory in section.owned_directories:
            if not any(path_within(_norm(directory), prefix) for prefix in allowed):
                defects.append(
                    PlanDefect(
                        code="OUT_OF_BOUNDARY",
                        module=section.module,
                        detail=f"{directory} is outside the paths owned by {section.module}",
                        source="DETERMINISTIC",
                    )
                )
    return defects


def _norm(path: str) -> str:
    return normalize_branch_path(path)


class ImplementationPlannerLoop:
    def __init__(
        self,
        session: AsyncSession,
        launcher: AgentLauncherProtocol,
        authority: ArchitectAuthorityService | None = None,
        settings_reader: RoleSettingsReader | None = None,
    ) -> None:
        self._session = session
        self._launcher = launcher
        self._authority = authority or ArchitectAuthorityService(session, launcher)
        self._issues = IssueHubRepository(session)
        self._settings = settings_reader

    async def generate_verified_plan(
        self,
        mission_id: str,
        arch_lock: ArchitectureLockRecord,
        replan_directive: ReplanDirective | None = None,
        max_retries: int | None = None,
    ) -> VerifiedImplementationPlan:
        if max_retries is None:
            max_retries = 3
            if self._settings is not None:
                max_retries = (await self._settings.effective(PLANNER_ROLE)).max_retries
        if arch_lock.status != "LOCKED":
            raise ArchitectureNotLockedError("planning requires a LOCKED architecture record")
        if max_retries < 1:
            raise ValueError("max_retries must be at least 1")
        await self._authority.assert_version_current(mission_id, arch_lock.arch_version)
        retained: list[ImplementationPlanSection] = []
        target_modules = set(arch_lock.spec.module_names())
        if replan_directive is not None:
            retained, target_modules = await self._replan_scope(
                mission_id, arch_lock, replan_directive
            )

        plan_id = uuid4().hex
        notes = await self._base_notes(mission_id, arch_lock)
        drafted = await self._draft(mission_id, arch_lock, notes, target_modules, retained)
        sections = self._merge(arch_lock, retained, drafted)
        attempts = 1
        improvements: list[str] = []
        challenged = False
        while True:
            report = await self._verify(mission_id, arch_lock, sections, notes)
            if report.passed and not challenged:
                challenged = True
                improvements, improved = await self._challenge(
                    mission_id, arch_lock, sections, notes
                )
                if improvements:
                    sections = improved
                    continue
            if report.passed:
                return await self._finish(
                    plan_id, mission_id, arch_lock, sections, report, improvements, attempts, "OK"
                )
            if attempts >= max_retries:
                return await self._finish(
                    plan_id,
                    mission_id,
                    arch_lock,
                    sections,
                    report,
                    improvements,
                    attempts,
                    "ESCALATED",
                )
            sections = await self._repair(mission_id, arch_lock, sections, report, notes)
            attempts += 1

    async def latest_verified_plan(
        self, mission_id: str, arch_version: int | None = None
    ) -> VerifiedImplementationPlan | None:
        stmt = (
            select(ImplementationPlanRow)
            .where(ImplementationPlanRow.mission_id == mission_id)
            .where(ImplementationPlanRow.status == "VERIFIED")
            .order_by(ImplementationPlanRow.created_at.desc(), ImplementationPlanRow.plan_id)
        )
        if arch_version is not None:
            stmt = stmt.where(ImplementationPlanRow.arch_version == arch_version)
        row = (await self._session.scalars(stmt)).first()
        return VerifiedImplementationPlan.model_validate(row.plan_json) if row else None

    async def _replan_scope(
        self, mission_id: str, lock: ArchitectureLockRecord, directive: ReplanDirective
    ) -> tuple[list[ImplementationPlanSection], set[str]]:
        if directive.mission_id != mission_id or directive.to_version != lock.arch_version:
            raise ValueError("replan directive does not target the supplied architecture lock")
        previous = await self.latest_verified_plan(mission_id, directive.from_version)
        if previous is None:
            raise LookupError(f"no verified plan exists for architecture v{directive.from_version}")
        affected = set(directive.affected_modules)
        known = set(lock.spec.module_names())
        retained = [s for s in previous.sections if s.module not in affected and s.module in known]
        missing = known - {s.module for s in retained}
        return retained, missing | (affected & known)

    async def _base_notes(
        self, mission_id: str, lock: ArchitectureLockRecord
    ) -> list[AuthorizedNoteSlice]:
        _, charter_notes = await charter_context(self._session, mission_id)
        architecture = AuthorizedNoteSlice(
            note_id=lock.lock_id,
            path=f"locked_architecture_v{lock.arch_version}",
            content=lock.spec.model_dump_json(),
        )
        return [*charter_notes, architecture]

    async def _draft(
        self,
        mission_id: str,
        lock: ArchitectureLockRecord,
        notes: list[AuthorizedNoteSlice],
        target: set[str],
        retained: list[ImplementationPlanSection],
    ) -> list[ImplementationPlanSection]:
        extra = [
            AuthorizedNoteSlice(
                note_id=f"retained-{s.section_id}",
                path="retained_section",
                content=s.model_dump_json(),
            )
            for s in retained
        ]
        research = await self._authority.research_notes(mission_id)
        result = await launch_role(
            self._launcher,
            role="implementation-planner",
            mode="plan-draft",
            mission_id=mission_id,
            task_id=f"plan-draft-{mission_id}-v{lock.arch_version}",
            instructions=DRAFT_INSTRUCTIONS,
            objective=f"{DRAFT_INSTRUCTIONS}\nPlan these modules only: {sorted(target)}",
            notes=[*notes, *research, *extra],
            schema=PLAN_SCHEMA,
            output_model=ImplementationPlanDraft,
        )
        sections = ImplementationPlanDraft.model_validate(result.structured_output).sections
        stray = sorted({s.module for s in sections} - target)
        if stray and retained:
            raise PlanFixScopeError(f"planner drafted sections outside the replan scope: {stray}")
        return list(sections)

    @staticmethod
    def _merge(
        lock: ArchitectureLockRecord,
        retained: list[ImplementationPlanSection],
        drafted: list[ImplementationPlanSection],
    ) -> list[ImplementationPlanSection]:
        sections = [*retained, *drafted]
        order = {name: i for i, name in enumerate(lock.spec.module_names())}
        return sorted(sections, key=lambda s: (order.get(s.module, len(order)), s.section_id))

    async def _verify(
        self,
        mission_id: str,
        lock: ArchitectureLockRecord,
        sections: list[ImplementationPlanSection],
        notes: list[AuthorizedNoteSlice],
    ) -> PlanVerificationReport:
        defects = check_plan(lock, sections)
        plan_note = AuthorizedNoteSlice(
            note_id=f"plan-{uuid4().hex[:12]}",
            path="candidate_plan",
            content=ImplementationPlanDraft(sections=sections).model_dump_json(),
        )
        result = await launch_role(
            self._launcher,
            role="split-verifier",
            mode="plan-verify",
            mission_id=mission_id,
            task_id=f"plan-verify-{mission_id}-v{lock.arch_version}",
            instructions=VERIFY_INSTRUCTIONS,
            objective=VERIFY_INSTRUCTIONS,
            notes=[*notes, plan_note],
            schema=VERIFY_SCHEMA,
            output_model=_AIReport,
        )
        ai = _AIReport.model_validate(result.structured_output)
        defects += [
            PlanDefect(code=d.code, module=d.group_slug, detail=d.detail, source="AI")
            for d in ai.defects
        ]
        defects += [
            PlanDefect(code="UNCOVERED", module=None, detail=text, source="AI")
            for text in ai.uncovered_domains
        ]
        return PlanVerificationReport(
            passed=ai.passed and not defects,
            defects=defects,
            checked_modules=lock.spec.module_names(),
        )

    async def _challenge(
        self,
        mission_id: str,
        lock: ArchitectureLockRecord,
        sections: list[ImplementationPlanSection],
        notes: list[AuthorizedNoteSlice],
    ) -> tuple[list[str], list[ImplementationPlanSection]]:
        plan_note = AuthorizedNoteSlice(
            note_id=f"plan-{uuid4().hex[:12]}",
            path="verified_plan",
            content=ImplementationPlanDraft(sections=sections).model_dump_json(),
        )
        result = await launch_role(
            self._launcher,
            role="challenger",
            mode="plan-challenge",
            mission_id=mission_id,
            task_id=f"plan-challenge-{mission_id}-v{lock.arch_version}",
            instructions=CHALLENGE_INSTRUCTIONS,
            objective=CHALLENGE_INSTRUCTIONS,
            notes=[*notes, plan_note],
            schema=CHALLENGE_SCHEMA,
            output_model=ChallengerAssessment,
        )
        assessment = ChallengerAssessment.model_validate(result.structured_output)
        if assessment.disposition is ChallengerDisposition.NO_MATERIAL_IMPROVEMENT:
            return [], sections
        improvements = [*assessment.better_alternatives, *assessment.overlooked_risks]
        improve = await launch_role(
            self._launcher,
            role="implementation-planner",
            mode="plan-improve",
            mission_id=mission_id,
            task_id=f"plan-improve-{mission_id}-v{lock.arch_version}",
            instructions=IMPROVE_INSTRUCTIONS,
            objective=f"{IMPROVE_INSTRUCTIONS}\nImprovements:\n- " + "\n- ".join(improvements),
            notes=[*notes, plan_note],
            schema=PLAN_SCHEMA,
            output_model=ImplementationPlanDraft,
        )
        improved = list(ImplementationPlanDraft.model_validate(improve.structured_output).sections)
        if {s.module for s in improved} != {s.module for s in sections}:
            raise PlanFixScopeError("plan improvement changed the set of planned modules")
        return improvements, improved

    async def _repair(
        self,
        mission_id: str,
        lock: ArchitectureLockRecord,
        sections: list[ImplementationPlanSection],
        report: PlanVerificationReport,
        notes: list[AuthorizedNoteSlice],
    ) -> list[ImplementationPlanSection]:
        all_modules = set(lock.spec.module_names()) | {s.module for s in sections}
        failed = {d.module for d in report.defects if d.module}
        if any(d.module is None for d in report.defects):
            failed = set(all_modules)
        modules = {m.name: m for m in lock.spec.modules}
        packet_notes = [
            AuthorizedNoteSlice(
                note_id=f"failed-{s.section_id}",
                path="failed_section",
                content=s.model_dump_json(),
            )
            for s in sections
            if s.module in failed
        ] + [
            AuthorizedNoteSlice(
                note_id=f"module-{name}",
                path="module_spec",
                content=modules[name].model_dump_json(),
            )
            for name in sorted(failed)
            if name in modules
        ]
        packet_notes.append(
            AuthorizedNoteSlice(
                note_id=f"defects-{uuid4().hex[:12]}",
                path="defects",
                content=report.model_dump_json(),
            )
        )
        charter_notes = [n for n in notes if n.path == "charter"]
        result = await launch_role(
            self._launcher,
            role="implementation-planner",
            mode="plan-fix",
            mission_id=mission_id,
            task_id=f"plan-fix-{mission_id}-v{lock.arch_version}",
            instructions=FIX_INSTRUCTIONS,
            objective=f"{FIX_INSTRUCTIONS}\nFailed modules: {sorted(failed)}",
            notes=[*charter_notes, *packet_notes],
            schema=PLAN_SCHEMA,
            output_model=ImplementationPlanDraft,
        )
        fixed = ImplementationPlanDraft.model_validate(result.structured_output).sections
        stray = sorted({s.module for s in fixed} - failed)
        if stray:
            raise PlanFixScopeError(f"repair touched modules outside the failed set: {stray}")
        kept = [s for s in sections if s.module not in failed]
        return self._merge(lock, kept, list(fixed))

    async def _finish(
        self,
        plan_id: str,
        mission_id: str,
        lock: ArchitectureLockRecord,
        sections: list[ImplementationPlanSection],
        report: PlanVerificationReport,
        improvements: list[str],
        attempts: int,
        outcome: Literal["OK", "ESCALATED"],
    ) -> VerifiedImplementationPlan:
        status: Literal["VERIFIED", "ESCALATED"] = "VERIFIED" if outcome == "OK" else "ESCALATED"
        plan = VerifiedImplementationPlan(
            plan_id=plan_id,
            mission_id=mission_id,
            arch_version=lock.arch_version,
            sections=sections,
            verification_report=report,
            challenger_improvements_applied=improvements,
            attempt_count=attempts,
            status=status,
        )
        self._session.add(
            ImplementationPlanRow(
                plan_id=plan_id,
                mission_id=mission_id,
                arch_version=lock.arch_version,
                status=status,
                attempt_count=attempts,
                plan_json=plan.model_dump(mode="json"),
            )
        )
        await self._session.flush()
        if status == "ESCALATED":
            detail = "; ".join(f"[{d.code}] {d.detail}" for d in report.defects)
            await self._issues.open_issue(
                mission_id,
                IssueCreate(
                    issue_type=IssueType.PLANNING_ESCALATION,
                    severity=IssueSeverity.MANDATORY,
                    title="Implementation plan failed verification after bounded repairs",
                    description=clamp(
                        f"After {attempts} attempts the plan still fails: {detail}", 8000
                    ),
                    evidence_refs=[f"implementation_plan:{plan_id}"],
                    recommended_action="Master triage: revise the architecture or the plan scope.",
                ),
                opened_by_agent_id="implementation-planner-loop",
                opened_by_run_id=f"plan-loop-{plan_id}",
                opened_by_role="MASTER",
            )
        await log_outcome(
            self._session,
            mission_id,
            name="implementation-planner",
            task_id=f"plan-{plan_id}",
            summary=f"Implementation plan {status} after {attempts} attempts",
            outputs=[f"implementation_plan:{plan_id}"],
            status="COMPLETED" if status == "VERIFIED" else "FAILED",
            next_step="task splitting" if status == "VERIFIED" else "master triage",
        )
        return plan
