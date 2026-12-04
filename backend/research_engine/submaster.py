"""Temporary, branch-scoped Submaster sessions with backend-enforced isolation."""

import re
from typing import Literal, Protocol
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts import AuthorizedNoteSlice, UntrustedContentItem
from backend.contracts.permissions import (
    AccessAction,
    AgentRole,
    HubZone,
    PermissionRequest,
    normalize_branch_path,
    path_within,
)
from backend.knowledge_hub import (
    CrossAgentRequestQueue,
    ResearchRequestCreate,
    SharedWatchlistService,
    SummaryNoteService,
    SummaryNoteWrite,
)
from backend.knowledge_hub.access_control import CapabilityGrantRow
from backend.mission_engine.controller import AgentLauncherProtocol
from backend.permissions import PermissionReviewService
from backend.research_engine._common import (
    CHARTER_PATH,
    RESEARCH,
    launch_role,
    log_completion,
    scoped_access,
    write_json,
)
from backend.research_engine.research_splitter import (
    SPLIT_INSTRUCTIONS,
    ResearchGroupNode,
    ResearchPointSpec,
    ResearchTopicNode,
    ResearchTree,
    SplitBudget,
    enforce_budget,
)
from backend.research_engine.sanitizer import UntrustedContentSanitizer

BRANCH_SCHEMA = {"topics": "array"}
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


class BranchSplitRejectedError(Exception):
    pass


class _Verdict(Protocol):
    @property
    def passed(self) -> bool: ...


class BranchTreeVerifier(Protocol):
    async def verify_tree_once(
        self,
        mission_id: str,
        charter_summary_path: str,
        candidate_tree: ResearchTree,
        budget: SplitBudget,
    ) -> _Verdict: ...


class BranchOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    topics: list[ResearchTopicNode]


class SubmasterBranchPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mission_id: str
    group_slug: str
    branch_path: str
    topics: list[ResearchTopicNode]
    point_specs: list[ResearchPointSpec]
    grant_revoked: bool


class BranchAccessOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: str
    approved_grant_id: str | None
    cross_request_id: str | None
    alternative_summary_path: str | None
    rationale: str


class SubmasterCoordinator:
    def __init__(
        self,
        session: AsyncSession,
        launcher: AgentLauncherProtocol,
        permissions: PermissionReviewService | None = None,
        branch_verifier: BranchTreeVerifier | None = None,
        sanitizer: UntrustedContentSanitizer | None = None,
    ) -> None:
        self._session = session
        self._launcher = launcher
        self._permissions = permissions or PermissionReviewService(session, launcher)
        self._branch_verifier = branch_verifier
        self._sanitizer = sanitizer or UntrustedContentSanitizer()

    async def decompose_group_branch(
        self, mission_id: str, group: ResearchGroupNode, budget: SplitBudget
    ) -> SubmasterBranchPlan:
        slug = group.group_slug
        branch = f"Research/{slug}"
        plan_path = f"{branch}/branch_plan.json"
        task_id = f"submaster-{slug}"
        async with scoped_access(
            self._session,
            mission_id,
            role=AgentRole.SUBMASTER,
            name=f"submaster-{slug}",
            task_id=task_id,
            read=[branch],
            write=[branch],
        ) as access:
            grant_id = access.grant_id
            await access.require(AccessAction.READ, HubZone.SUMMARY_NOTES, branch)
            await access.require(AccessAction.READ, HubZone.SHARED_WATCHLIST, "watchlist")
            notes = [
                AuthorizedNoteSlice(note_id=n.note_id, path=n.branch_path, content=n.summary)
                for n in await SummaryNoteService(self._session).get_summaries(mission_id, branch)
            ]
            watch = await SharedWatchlistService(self._session).list_active_entries(mission_id)
            result = await launch_role(
                self._launcher,
                role="research-splitter",
                mode="branch-split",
                mission_id=mission_id,
                task_id=task_id,
                instructions=SPLIT_INSTRUCTIONS,
                objective=(
                    f"Refine only the research group '{slug}' into topics and points. "
                    f"Budget: {budget.model_dump_json()}\n"
                    f"Group: {group.model_dump_json()}"
                ),
                notes=notes,
                untrusted=[
                    UntrustedContentItem(
                        source_id=f"watchlist-{w.entry_id}",
                        content=w.warning_text,
                        origin="watchlist",
                    )
                    for w in watch
                ],
                schema=BRANCH_SCHEMA,
                output_model=BranchOutput,
            )
            output = BranchOutput.model_validate(result.structured_output)
            refined = group.model_copy(update={"topics": output.topics})
            tree = ResearchTree.build(mission_id, [refined])
            enforce_budget(tree, budget)
            if self._branch_verifier is not None:
                report = await self._branch_verifier.verify_tree_once(
                    mission_id, CHARTER_PATH, tree, budget
                )
                if not report.passed:
                    raise BranchSplitRejectedError(f"branch '{slug}' failed split verification")
            points = [p for t in output.topics for p in t.points]
            await write_json(
                self._session, access, RESEARCH, plan_path, refined, f"Branch plan {slug}"
            )
            await access.require(AccessAction.WRITE, HubZone.SUMMARY_NOTES, branch)
            await SummaryNoteService(self._session).upsert_summary(
                mission_id,
                branch,
                SummaryNoteWrite(
                    summary=f"{group.title}: {len(output.topics)} topics, {len(points)} points",
                    evidence_refs=[plan_path],
                ),
                access.agent_id,
            )
            await log_completion(
                self._session,
                access,
                summary=f"Branch {slug} decomposed into {len(points)} points",
                outputs=[plan_path],
                next_step="point research",
            )
        return SubmasterBranchPlan(
            mission_id=mission_id,
            group_slug=slug,
            branch_path=branch,
            topics=output.topics,
            point_specs=points,
            grant_revoked=await self._grant_revoked(grant_id),
        )

    async def handle_cross_branch_need(
        self,
        mission_id: str,
        group_slug: str,
        target_path: str,
        reason: str,
        mode: Literal["PERMISSION", "CROSS_REQUEST"],
    ) -> BranchAccessOutcome:
        if not _SLUG.fullmatch(group_slug):
            raise ValueError(f"invalid group slug {group_slug!r}")
        target = normalize_branch_path(target_path)
        if path_within(target, f"Research/{group_slug}"):
            raise ValueError("target is inside the submaster's own branch")
        if mode == "PERMISSION":
            decision = await self._permissions.evaluate_request(
                mission_id,
                PermissionRequest(
                    request_id=uuid4().hex,
                    requesting_agent_id=f"submaster-{group_slug}",
                    requesting_run_id=f"submaster-run-{uuid4().hex[:12]}",
                    requesting_role=AgentRole.SUBMASTER,
                    task_id=f"submaster-{group_slug}",
                    zone=RESEARCH,
                    requested_path=target,
                    action=AccessAction.READ,
                    reason=reason[:2000],
                ),
            )
            return BranchAccessOutcome(
                mode=mode,
                approved_grant_id=decision.issued_grant_id,
                cross_request_id=None,
                alternative_summary_path=decision.alternative_summary_path,
                rationale=decision.rationale,
            )
        if mode == "CROSS_REQUEST":
            finding = self._sanitizer.sanitize(reason, f"submaster-{group_slug}", max_chars=3500)
            queued = await CrossAgentRequestQueue(self._session).enqueue_request(
                mission_id,
                ResearchRequestCreate(finding=finding.safe_excerpt, suggested_destination=target),
                source_agent_id=f"submaster-{group_slug}",
            )
            return BranchAccessOutcome(
                mode=mode,
                approved_grant_id=None,
                cross_request_id=queued.request_id,
                alternative_summary_path=None,
                rationale="queued as an open cross-agent research request",
            )
        raise ValueError(f"unsupported mode {mode!r}")

    async def _grant_revoked(self, grant_id: str | None) -> bool:
        if grant_id is None:
            return False
        row = await self._session.scalar(
            select(CapabilityGrantRow).where(CapabilityGrantRow.grant_id == grant_id)
        )
        if row is not None:
            await self._session.refresh(row)
        return bool(row and row.revoked)
