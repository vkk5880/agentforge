"""Stage 05: bounded Group -> Topic -> Point decomposition of verified broad research."""

import json
from typing import Annotated
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts.permissions import AgentRole
from backend.mission_engine.controller import AgentLauncherProtocol
from backend.research_engine._common import (
    RESEARCH,
    charter_context,
    launch_role,
    log_completion,
    note_of,
    read_artifact,
    scoped_access,
    write_json,
)

PLAN_PREFIX = "Research/Plan"
SPLIT_TREE_PATH = f"{PLAN_PREFIX}/split_tree.json"
SPLIT_SCHEMA = {"groups": "array"}
SPLIT_INSTRUCTIONS = (
    "Split the verified research into groups, topics and points. Every point needs a unique id, "
    "a measurable investigative question and success criteria. Do not overlap scopes and do not "
    "research or decide architecture."
)

Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]
PointId = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9]{0,15}-\d{3}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
_FROZEN = ConfigDict(extra="forbid", frozen=True)


class SplitBudget(BaseModel):
    model_config = _FROZEN

    max_depth: int = Field(default=3, ge=1, le=3)
    max_groups: int = Field(default=8, ge=1)
    max_points_per_topic: int = Field(default=6, ge=1)
    max_total_points: int = Field(default=40, ge=1)
    min_question_chars: int = Field(default=12, ge=1)


class ResearchPointSpec(BaseModel):
    model_config = _FROZEN

    point_id: PointId
    group_slug: Slug
    topic_slug: Slug
    title: Text
    question: Text
    success_criteria: list[Text] = Field(min_length=1)


class ResearchTopicNode(BaseModel):
    model_config = _FROZEN

    topic_slug: Slug
    title: Text
    points: list[ResearchPointSpec] = Field(default_factory=list)


class ResearchGroupNode(BaseModel):
    model_config = _FROZEN

    group_slug: Slug
    title: Text
    summary: str = Field(default="", max_length=2000)
    topics: list[ResearchTopicNode] = Field(default_factory=list)


class ResearchTree(BaseModel):
    model_config = _FROZEN

    mission_id: str
    tree_id: str
    groups: list[ResearchGroupNode]
    total_points: int
    max_depth_observed: int

    @classmethod
    def build(
        cls, mission_id: str, groups: list[ResearchGroupNode], tree_id: str | None = None
    ) -> "ResearchTree":
        return cls(
            mission_id=mission_id,
            tree_id=tree_id or uuid4().hex,
            groups=groups,
            total_points=sum(len(t.points) for g in groups for t in g.topics),
            max_depth_observed=max((_group_depth(g) for g in groups), default=0),
        )


class TreeViolation(BaseModel):
    model_config = _FROZEN

    code: str
    group_slug: str | None = None
    detail: str


class SplitBudgetError(ValueError):
    def __init__(self, violations: list[TreeViolation]) -> None:
        super().__init__("; ".join(f"{v.code}: {v.detail}" for v in violations))
        self.violations = violations


class SplitOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    groups: list[ResearchGroupNode]


def _group_depth(group: ResearchGroupNode) -> int:
    if not group.topics:
        return 1
    return 3 if any(t.points for t in group.topics) else 2


def check_tree(tree: ResearchTree, budget: SplitBudget) -> list[TreeViolation]:
    """Deterministic structural checks. Returns every violation found, never raises."""
    found: list[TreeViolation] = []
    if tree.max_depth_observed > budget.max_depth:
        found.append(
            TreeViolation(
                code="DEPTH",
                detail=f"depth {tree.max_depth_observed} exceeds max_depth {budget.max_depth}",
            )
        )
    if len(tree.groups) > budget.max_groups:
        found.append(
            TreeViolation(
                code="GROUP_COUNT",
                detail=f"{len(tree.groups)} groups exceed max_groups {budget.max_groups}",
            )
        )
    actual_total = sum(len(t.points) for g in tree.groups for t in g.topics)
    if actual_total != tree.total_points:
        found.append(
            TreeViolation(code="TOTAL_MISMATCH", detail="total_points disagrees with the tree")
        )
    if actual_total > budget.max_total_points:
        found.append(
            TreeViolation(
                code="TOTAL_POINTS",
                detail=f"{actual_total} points exceed max_total_points {budget.max_total_points}",
            )
        )
    seen_groups: set[str] = set()
    seen_points: set[str] = set()
    for group in tree.groups:
        slug = group.group_slug
        if slug in seen_groups:
            found.append(TreeViolation(code="DUPLICATE_GROUP", group_slug=slug, detail=slug))
        seen_groups.add(slug)
        seen_topics: set[str] = set()
        for topic in group.topics:
            if topic.topic_slug in seen_topics:
                found.append(
                    TreeViolation(
                        code="DUPLICATE_TOPIC", group_slug=slug, detail=f"{slug}/{topic.topic_slug}"
                    )
                )
            seen_topics.add(topic.topic_slug)
            if len(topic.points) > budget.max_points_per_topic:
                found.append(
                    TreeViolation(
                        code="TOPIC_POINTS",
                        group_slug=slug,
                        detail=(
                            f"topic {topic.topic_slug} has {len(topic.points)} points, "
                            f"limit {budget.max_points_per_topic}"
                        ),
                    )
                )
            for point in topic.points:
                if point.point_id in seen_points:
                    found.append(
                        TreeViolation(
                            code="DUPLICATE_POINT_ID", group_slug=slug, detail=point.point_id
                        )
                    )
                seen_points.add(point.point_id)
                if point.group_slug != slug or point.topic_slug != topic.topic_slug:
                    found.append(
                        TreeViolation(
                            code="PARENT_MISMATCH",
                            group_slug=slug,
                            detail=f"{point.point_id} is filed under the wrong group or topic",
                        )
                    )
                if len(point.question.strip()) < budget.min_question_chars:
                    found.append(
                        TreeViolation(
                            code="VAGUE_QUESTION",
                            group_slug=slug,
                            detail=f"{point.point_id} question is too short to be measurable",
                        )
                    )
    return found


def enforce_budget(tree: ResearchTree, budget: SplitBudget) -> None:
    violations = check_tree(tree, budget)
    if violations:
        raise SplitBudgetError(violations)


class ResearchSplitterService:
    def __init__(self, session: AsyncSession, launcher: AgentLauncherProtocol) -> None:
        self._session = session
        self._launcher = launcher

    async def request_split(
        self, mission_id: str, verified_report_path: str, budget: SplitBudget
    ) -> ResearchTree:
        """Run one fresh splitter session. The candidate is returned unvalidated and unsaved."""
        task_id = f"research-split-{mission_id}-{uuid4().hex[:8]}"
        constraints, charter_notes = await charter_context(self._session, mission_id)
        async with scoped_access(
            self._session,
            mission_id,
            role=AgentRole.MASTER,
            name="research-splitter",
            task_id=task_id,
            read=[verified_report_path],
        ) as access:
            report = await read_artifact(self._session, access, RESEARCH, verified_report_path)
            result = await launch_role(
                self._launcher,
                role="research-splitter",
                mode="split",
                mission_id=mission_id,
                task_id=task_id,
                instructions=SPLIT_INSTRUCTIONS,
                objective=f"{SPLIT_INSTRUCTIONS}\nBudget: {budget.model_dump_json()}",
                constraints=constraints,
                notes=[note_of(report), *charter_notes],
                schema=SPLIT_SCHEMA,
                output_model=SplitOutput,
            )
            output = SplitOutput.model_validate(result.structured_output)
            await log_completion(
                self._session,
                access,
                summary=f"Candidate split with {len(output.groups)} groups",
                outputs=[],
            )
        return ResearchTree.build(mission_id, output.groups)

    async def split_broad_research(
        self, mission_id: str, verified_report_path: str, budget: SplitBudget
    ) -> ResearchTree:
        tree = await self.request_split(mission_id, verified_report_path, budget)
        enforce_budget(tree, budget)  # raises before anything reaches the Hub
        await self.persist_tree(mission_id, tree, SPLIT_TREE_PATH)
        return tree

    async def persist_tree(self, mission_id: str, tree: ResearchTree, path: str) -> None:
        async with scoped_access(
            self._session,
            mission_id,
            role=AgentRole.MASTER,
            name="research-splitter",
            task_id=f"persist-tree-{tree.tree_id}",
            write=[path],
        ) as access:
            await write_json(self._session, access, RESEARCH, path, tree, "Research tree")
            await log_completion(
                self._session,
                access,
                summary=f"Saved research tree {tree.tree_id} ({tree.total_points} points)",
                outputs=[path],
            )


def tree_json(tree: ResearchTree) -> str:
    return json.dumps(tree.model_dump(mode="json"), sort_keys=True)
