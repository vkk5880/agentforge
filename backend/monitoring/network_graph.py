"""Assemble the live Agent Network graph from existing rows. Nothing is stored or invented.

Sources: agent run audits, agent passports (cost, status), hub access audits (agents only,
the dashboard's own reads are not agents and are left out), permission
decisions with their logged requests and human resolutions, and Mission Guardian issues.

``spawned_by`` links: a permission-agent run is spawned by the run that filed the request (both
ids are recorded on the decision). Every other audited run is spawned by the latest earlier
Master run of the mission, else by the mission node. The audit rows carry no parent field, so
that second rule follows from the recorded order and roles only, so those edges carry
``inferred=true``. Recording a parent run id was not possible: the launcher is not told which
run asked for the spawn.
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts.graph import (
    DASHBOARD_RUN_ID,
    ISSUE_HUB_ID,
    KNOWLEDGE_HUB_ID,
    GraphEdge,
    GraphNode,
    MissionGraph,
    PermissionRequestEdge,
    RunStatus,
    guardian_issue_edge,
    hub_access_edge,
    map_run_status,
    mission_node_id,
    permission_edge_id,
    run_node_id,
    spawned_by_edge,
)
from backend.contracts.issues import IssueRecord
from backend.db.models import AgentRunAuditRow, MissionRow
from backend.issue_hub import IssueHubRepository
from backend.knowledge_hub.access_audit import HubAccessAuditRow
from backend.monitoring.agent_passport import PassportRow
from backend.permissions.human_resolution import PermissionResolutionRow
from backend.permissions.policy_enforcer import PermissionDecisionRow, PermissionRequestLogRow

GUARDIAN_ROLE = "MISSION_GUARDIAN"


def run_node(
    row: AgentRunAuditRow, cost: Decimal | None = None, status: RunStatus | None = None
) -> GraphNode:
    return GraphNode(
        id=run_node_id(row.run_id),
        kind="run",
        label=row.agent_role,
        role=row.agent_role,
        status=status or map_run_status(row.status),
        cost_usd=cost,
        task_id=row.task_id,
        summary=row.summary[:500],
        updated_at=row.created_at,
    )


def permission_edge(
    decision: PermissionDecisionRow,
    request: PermissionRequestLogRow | None,
    resolution: PermissionResolutionRow | None,
) -> PermissionRequestEdge:
    outcome = decision.outcome
    return PermissionRequestEdge(
        id=permission_edge_id(decision.decision_id),
        source=run_node_id(decision.requesting_run_id),
        request_id=decision.request_id,
        decision_id=decision.decision_id,
        zone=request.zone if request else None,
        path=request.requested_path if request else None,
        action=request.action if request else None,
        decision=outcome,
        rationale=decision.rationale,
        requires_human_approval=decision.requires_human_approval,
        pending_review=outcome != "APPROVE" and resolution is None,
        resolved_decision=resolution.outcome if resolution else None,
        resolved_by=resolution.resolved_by if resolution else None,
        created_at=decision.created_at,
    )


def permission_edge_event(edge: PermissionRequestEdge) -> dict[str, Any]:
    """Stream payload of a permission edge: no rationale and no resolver id. The stream is not
    gated, so those fields are only served by the gated graph endpoint."""
    return edge.model_dump(mode="json", exclude={"rationale", "resolved_by"})


async def load_permission_edge(
    session: AsyncSession, mission_id: str, decision_id: str
) -> PermissionRequestEdge | None:
    decision = await session.scalar(
        select(PermissionDecisionRow).where(
            PermissionDecisionRow.mission_id == mission_id,
            PermissionDecisionRow.decision_id == decision_id,
        )
    )
    if decision is None:
        return None
    request = await session.scalar(
        select(PermissionRequestLogRow)
        .where(
            PermissionRequestLogRow.mission_id == mission_id,
            PermissionRequestLogRow.request_id == decision.request_id,
        )
        .order_by(PermissionRequestLogRow.id.desc())
        .limit(1)
    )
    resolution = await session.scalar(
        select(PermissionResolutionRow).where(PermissionResolutionRow.decision_id == decision_id)
    )
    return permission_edge(decision, request, resolution)


class _Nodes:
    """Run nodes keyed by run id. An audited row wins over a hint seen in another record."""

    def __init__(self) -> None:
        self.by_run: dict[str, GraphNode] = {}
        self.order: list[str] = []

    def put(self, run_id: str, node: GraphNode, *, authoritative: bool) -> None:
        if run_id not in self.by_run:
            self.order.append(run_id)
            self.by_run[run_id] = node
        elif authoritative:
            self.by_run[run_id] = node

    def hint(self, run_id: str, role: str, status: RunStatus, task_id: str | None) -> None:
        self.put(
            run_id,
            GraphNode(
                id=run_node_id(run_id),
                kind="run",
                label=role,
                role=role,
                status=status,
                task_id=task_id,
            ),
            authoritative=False,
        )


class MissionGraphAssembler:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def assemble(self, mission_id: str) -> MissionGraph:
        mission = await self._session.get(MissionRow, mission_id)
        title = mission.title if mission else mission_id
        audits = list(
            await self._session.scalars(
                select(AgentRunAuditRow)
                .where(AgentRunAuditRow.mission_id == mission_id)
                .order_by(AgentRunAuditRow.created_at, AgentRunAuditRow.run_id)
            )
        )
        passports = {
            p.session_id: p
            for p in await self._session.scalars(
                select(PassportRow).where(PassportRow.mission_id == mission_id)
            )
        }
        decisions = list(
            await self._session.scalars(
                select(PermissionDecisionRow)
                .where(PermissionDecisionRow.mission_id == mission_id)
                .order_by(PermissionDecisionRow.id)
            )
        )
        requests = {
            r.request_id: r
            for r in await self._session.scalars(
                select(PermissionRequestLogRow)
                .where(PermissionRequestLogRow.mission_id == mission_id)
                .order_by(PermissionRequestLogRow.id)
            )
        }
        resolutions = {
            r.decision_id: r
            for r in await self._session.scalars(
                select(PermissionResolutionRow).where(
                    PermissionResolutionRow.mission_id == mission_id
                )
            )
        }
        access = list(
            await self._session.execute(
                select(
                    HubAccessAuditRow.run_id,
                    HubAccessAuditRow.role,
                    HubAccessAuditRow.task_id,
                    HubAccessAuditRow.action,
                    HubAccessAuditRow.zone,
                    HubAccessAuditRow.path,
                    HubAccessAuditRow.allowed,
                    func.count(HubAccessAuditRow.id),
                    func.max(HubAccessAuditRow.created_at),
                )
                .where(
                    HubAccessAuditRow.mission_id == mission_id,
                    HubAccessAuditRow.run_id != DASHBOARD_RUN_ID,
                )
                .group_by(
                    HubAccessAuditRow.run_id,
                    HubAccessAuditRow.role,
                    HubAccessAuditRow.task_id,
                    HubAccessAuditRow.action,
                    HubAccessAuditRow.zone,
                    HubAccessAuditRow.path,
                    HubAccessAuditRow.allowed,
                )
                .order_by(func.min(HubAccessAuditRow.id))
            )
        )
        issues = [
            i
            for i in await IssueHubRepository(self._session).list_issues(mission_id)
            if i.opened_by_role == GUARDIAN_ROLE
        ]

        nodes = _Nodes()
        edges: list[GraphEdge] = []
        root = mission_node_id(mission_id)

        def cost_of(run_id: str) -> Decimal | None:
            passport = passports.get(run_id)
            return Decimal(passport.cost_usd) if passport else None

        # a permission-agent run hangs under the run that filed the request, not under Master
        reviewer_runs = {d.session_run_id for d in decisions}
        latest_master: str | None = None
        for row in audits:
            status = map_run_status(row.status)
            passport = passports.get(row.run_id)
            if passport is not None and status == "done":
                status = map_run_status(passport.status)
            nodes.put(row.run_id, run_node(row, cost_of(row.run_id), status), authoritative=True)
            parent = latest_master if row.agent_role != "master" and latest_master else None
            if row.run_id not in reviewer_runs:
                # only a Master run's link to the mission is structural; every other parent is
                # a guess from order and role, so the edge says so
                edges.append(
                    spawned_by_edge(
                        run_node_id(row.run_id), parent or root, row.agent_role != "master"
                    )
                )
            if row.agent_role == "master":
                latest_master = run_node_id(row.run_id)

        for decision in decisions:
            request = requests.get(decision.request_id)
            nodes.hint(
                decision.requesting_run_id,
                request.requesting_role if request else "agent",
                "running",
                decision.task_id,
            )
            nodes.hint(decision.session_run_id, "permission-agent", "done", None)
            edges.append(
                spawned_by_edge(
                    run_node_id(decision.session_run_id), run_node_id(decision.requesting_run_id)
                )
            )
            edges.append(permission_edge(decision, request, resolutions.get(decision.decision_id)))

        for run_id, role, task_id, action, zone, path, allowed, count, last_at in access:
            nodes.hint(run_id, role, "running", task_id)
            edges.append(
                hub_access_edge(
                    run_id,
                    action,
                    zone,
                    path,
                    allowed,
                    int(count),
                    last_at if last_at.tzinfo else last_at.replace(tzinfo=UTC),
                )
            )

        for issue in issues:
            nodes.hint(issue.opened_by_run_id, GUARDIAN_ROLE, "done", issue.affected_task_id)
            edges.append(guardian_issue_edge(issue))

        graph_nodes = [
            GraphNode(id=root, kind="mission", label=title),
            GraphNode(id=KNOWLEDGE_HUB_ID, kind="knowledge_hub", label="Knowledge Hub"),
            GraphNode(id=ISSUE_HUB_ID, kind="issue_hub", label="Issue Hub"),
            *(nodes.by_run[run_id] for run_id in nodes.order),
        ]
        sources = len(audits) + len(passports) + len(decisions) + len(resolutions)
        sources += sum(int(row[7]) for row in access) + len(issues)
        return MissionGraph(
            mission_id=mission_id,
            version=sources,
            generated_at=datetime.now(UTC),
            nodes=graph_nodes,
            edges=_dedupe(edges),
        )


def _dedupe(edges: list[GraphEdge]) -> list[GraphEdge]:
    seen: dict[str, GraphEdge] = {}
    for edge in edges:
        seen[edge.id] = edge
    return list(seen.values())


def issue_edge_payload(issue: IssueRecord) -> dict[str, object]:
    return guardian_issue_edge(issue).model_dump(mode="json")
