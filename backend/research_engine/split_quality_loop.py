"""Research splitting quality loop: split, independent verify, fresh fix, reverify."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts import AuthorizedNoteSlice
from backend.contracts.issues import IssueCreate, IssueSeverity, IssueType
from backend.contracts.permissions import AgentRole, HubZone
from backend.issue_hub import IssueHubRepository
from backend.mission_engine.controller import AgentLauncherProtocol
from backend.research_engine._common import (
    CHARTER_PATH,
    launch_role,
    log_completion,
    note_of,
    read_artifact,
    scoped_access,
)
from backend.research_engine.research_splitter import (
    PLAN_PREFIX,
    SPLIT_INSTRUCTIONS,
    ResearchGroupNode,
    ResearchSplitterService,
    ResearchTree,
    SplitBudget,
    check_tree,
)

VERIFIED_TREE_PATH = f"{PLAN_PREFIX}/verified_tree.json"
VERIFY_SCHEMA = {"passed": "boolean", "defects": "array", "uncovered_domains": "array"}
FIX_SCHEMA = {"groups": "array"}
_VERIFY_INSTRUCTIONS = (
    "Audit the candidate research tree against the charter. Report charter domains no group "
    "covers, overlapping or duplicate points, scope drift, trivial or over-broad points and "
    "budget breaches. Never edit the tree."
)
_FIX_INSTRUCTIONS = (
    f"{SPLIT_INSTRUCTIONS} Repair only the listed defects in the groups you are given and "
    "return the corrected groups."
)


class SplitFixScopeError(Exception):
    """A fixer tried to change a branch that was not part of the failed section."""


class SplitDefect(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    group_slug: str | None = None
    detail: str
    source: Literal["DETERMINISTIC", "AI"]


class SplitVerificationReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    defects: list[SplitDefect]
    duplicate_point_ids: list[str]
    uncovered_domains: list[str]


class VerifiedResearchTree(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tree: ResearchTree
    verification_report: SplitVerificationReport
    fix_rounds_used: int
    escalated_issue_id: str | None
    passed: bool


class _AIDefect(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    code: str = "AI_DEFECT"
    group_slug: str | None = None
    detail: str


class SplitAIReport(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    passed: bool
    defects: list[_AIDefect] = Field(default_factory=list)
    uncovered_domains: list[str] = Field(default_factory=list)


class SplitFixOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    groups: list[ResearchGroupNode]
    removed_group_slugs: list[str] = Field(default_factory=list)


def _scope_defects(tree: ResearchTree) -> list[SplitDefect]:
    """Duplicate and empty scopes that no budget number can reveal."""
    found: list[SplitDefect] = []
    seen_titles: dict[str, str] = {}
    seen_questions: dict[str, str] = {}
    for group in tree.groups:
        if not any(t.points for t in group.topics):
            found.append(
                SplitDefect(
                    code="EMPTY_GROUP",
                    group_slug=group.group_slug,
                    detail=f"group {group.group_slug} has no research points",
                    source="DETERMINISTIC",
                )
            )
        for topic in group.topics:
            for point in topic.points:
                for kind, text, seen in (
                    ("title", point.title, seen_titles),
                    ("question", point.question, seen_questions),
                ):
                    key = " ".join(text.lower().split())
                    if key in seen and seen[key] != point.point_id:
                        found.append(
                            SplitDefect(
                                code="DUPLICATE_POINT_SCOPE",
                                group_slug=group.group_slug,
                                detail=f"{point.point_id} repeats the {kind} of {seen[key]}",
                                source="DETERMINISTIC",
                            )
                        )
                    seen.setdefault(key, point.point_id)
    return found


class ResearchSplitQualityLoop:
    def __init__(
        self,
        session: AsyncSession,
        launcher: AgentLauncherProtocol,
        splitter: ResearchSplitterService | None = None,
    ) -> None:
        self._session = session
        self._launcher = launcher
        self._splitter = splitter or ResearchSplitterService(session, launcher)
        self._issues = IssueHubRepository(session)

    async def verify_tree_once(
        self,
        mission_id: str,
        charter_summary_path: str,
        candidate_tree: ResearchTree,
        budget: SplitBudget,
    ) -> SplitVerificationReport:
        defects = [
            SplitDefect(
                code=v.code, group_slug=v.group_slug, detail=v.detail, source="DETERMINISTIC"
            )
            for v in check_tree(candidate_tree, budget)
        ] + _scope_defects(candidate_tree)
        task_id = f"split-verify-{candidate_tree.tree_id}-{len(defects)}"
        async with scoped_access(
            self._session,
            mission_id,
            role=AgentRole.VERIFIER,
            name="split-verifier",
            task_id=task_id,
        ) as access:
            charter = await read_artifact(
                self._session, access, HubZone.MISSION_CHARTER, charter_summary_path
            )
            result = await launch_role(
                self._launcher,
                role="split-verifier",
                mode="split-verify",
                mission_id=mission_id,
                task_id=task_id,
                instructions=_VERIFY_INSTRUCTIONS,
                objective=f"{_VERIFY_INSTRUCTIONS}\nBudget: {budget.model_dump_json()}",
                notes=[
                    note_of(charter),
                    AuthorizedNoteSlice(
                        note_id=candidate_tree.tree_id,
                        path="candidate_tree",
                        content=candidate_tree.model_dump_json(),
                    ),
                ],
                schema=VERIFY_SCHEMA,
                output_model=SplitAIReport,
            )
            ai = SplitAIReport.model_validate(result.structured_output)
            defects += [
                SplitDefect(code=d.code, group_slug=d.group_slug, detail=d.detail, source="AI")
                for d in ai.defects
            ]
            passed = ai.passed and not defects and not ai.uncovered_domains
            await log_completion(
                self._session,
                access,
                summary=f"Split verification passed={passed} defects={len(defects)}",
                outputs=[],
                outstanding=[d.detail for d in defects][:100],
            )
        return SplitVerificationReport(
            passed=passed,
            defects=defects,
            duplicate_point_ids=sorted(
                {d.detail for d in defects if d.code == "DUPLICATE_POINT_ID"}
            ),
            uncovered_domains=ai.uncovered_domains,
        )

    async def run_verified_split(
        self,
        mission_id: str,
        verified_report_path: str,
        budget: SplitBudget,
        max_fix_rounds: int = 3,
    ) -> VerifiedResearchTree:
        if max_fix_rounds < 0:
            raise ValueError("max_fix_rounds must not be negative")
        tree = await self._splitter.request_split(mission_id, verified_report_path, budget)
        fix_rounds = 0
        while True:
            report = await self.verify_tree_once(mission_id, CHARTER_PATH, tree, budget)
            if report.passed:
                await self._splitter.persist_tree(mission_id, tree, VERIFIED_TREE_PATH)
                return VerifiedResearchTree(
                    tree=tree,
                    verification_report=report,
                    fix_rounds_used=fix_rounds,
                    escalated_issue_id=None,
                    passed=True,
                )
            if fix_rounds >= max_fix_rounds:
                issue_id = await self._escalate(
                    mission_id, verified_report_path, report, fix_rounds
                )
                return VerifiedResearchTree(
                    tree=tree,
                    verification_report=report,
                    fix_rounds_used=fix_rounds,
                    escalated_issue_id=issue_id,
                    passed=False,
                )
            tree = await self._fix(mission_id, tree, report, budget)
            fix_rounds += 1

    async def _fix(
        self,
        mission_id: str,
        tree: ResearchTree,
        report: SplitVerificationReport,
        budget: SplitBudget,
    ) -> ResearchTree:
        affected = {d.group_slug for d in report.defects if d.group_slug}
        if any(d.group_slug is None for d in report.defects):
            affected = {g.group_slug for g in tree.groups}  # a tree-wide defect fails every group
        section = [g for g in tree.groups if g.group_slug in affected]
        task_id = f"split-fix-{tree.tree_id}"
        async with scoped_access(
            self._session, mission_id, role=AgentRole.MASTER, name="split-fixer", task_id=task_id
        ) as access:
            charter = await read_artifact(
                self._session, access, HubZone.MISSION_CHARTER, CHARTER_PATH
            )
            failed = AuthorizedNoteSlice(
                note_id=f"failed-{tree.tree_id}",
                path="failed_section",
                content=ResearchTree.build(mission_id, section, tree.tree_id).model_dump_json(),
            )
            defects = AuthorizedNoteSlice(
                note_id=f"defects-{tree.tree_id}",
                path="defects",
                content=report.model_dump_json(),
            )
            result = await launch_role(
                self._launcher,
                role="research-splitter",
                mode="split-fix",
                mission_id=mission_id,
                task_id=task_id,
                instructions=_FIX_INSTRUCTIONS,
                objective=(
                    f"{_FIX_INSTRUCTIONS}\nBudget: {budget.model_dump_json()}\n"
                    f"Existing group slugs not to reuse: "
                    f"{sorted(g.group_slug for g in tree.groups if g.group_slug not in affected)}"
                ),
                notes=[note_of(charter), failed, defects],
                schema=FIX_SCHEMA,
                output_model=SplitFixOutput,
            )
            fixed = SplitFixOutput.model_validate(result.structured_output)
            merged = self._merge(mission_id, tree, affected, fixed)
            await log_completion(
                self._session,
                access,
                summary=f"Split fixer repaired {len(affected)} groups",
                outputs=[],
            )
        return merged

    @staticmethod
    def _merge(
        mission_id: str, tree: ResearchTree, affected: set[str], fixed: SplitFixOutput
    ) -> ResearchTree:
        existing = {g.group_slug for g in tree.groups}
        for group in fixed.groups:
            if group.group_slug in existing and group.group_slug not in affected:
                raise SplitFixScopeError(f"fixer touched verified group {group.group_slug!r}")
        for slug in fixed.removed_group_slugs:
            if slug not in affected:
                raise SplitFixScopeError(f"fixer removed unaffected group {slug!r}")
        replacements = {g.group_slug: g for g in fixed.groups}
        groups = [
            replacements.pop(g.group_slug, g)
            for g in tree.groups
            if g.group_slug not in fixed.removed_group_slugs or g.group_slug in replacements
        ]
        groups += list(replacements.values())
        return ResearchTree.build(mission_id, groups)

    async def _escalate(
        self, mission_id: str, report_path: str, report: SplitVerificationReport, rounds: int
    ) -> str:
        evidence = "; ".join(f"[{d.code}] {d.detail}" for d in report.defects)
        uncovered = ", ".join(report.uncovered_domains)
        issue = await self._issues.open_issue(
            mission_id,
            IssueCreate(
                issue_type=IssueType.PLAN_DECOMPOSITION,
                severity=IssueSeverity.MANDATORY,
                title="Research split failed verification after bounded repairs",
                description=(
                    f"After {rounds} fix rounds the split still has defects: {evidence}. "
                    f"Uncovered domains: {uncovered or 'none'}."
                )[:8000],
                evidence_refs=[report_path],
                recommended_action="Re-plan the research decomposition manually.",
            ),
            opened_by_agent_id="split-quality-loop",
            opened_by_run_id=f"split-loop-{mission_id}",
            opened_by_role="VERIFIER",
        )
        return issue.issue_id
