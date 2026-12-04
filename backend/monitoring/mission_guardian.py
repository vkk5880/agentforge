"""Mission Guardian 2.0: deterministic read-only checks plus an event-triggered fresh AI audit.

The Guardian can inspect mission state and open evidence-backed issues. It holds no write path
to the charter, hub notes, task plan, capability grants or worker worktrees.
"""

import hashlib
import json
import re
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts import AgentTaskPacket, UntrustedContentItem
from backend.contracts.graph import guardian_issue_edge
from backend.contracts.issues import IssueCreate, IssueRecord, IssueSeverity, IssueType
from backend.contracts.permissions import HubZone
from backend.db.models import AgentRunAuditRow, MissionTaskRow
from backend.issue_hub import IssueHubRepository
from backend.issue_hub.repository import IssueRow, IssueTransitionRow
from backend.knowledge_hub.repository import HubArtifactRow
from backend.mission_engine.controller import AgentLauncherProtocol
from backend.monitoring.events import MissionEventBroadcaster, SSEEventEnvelope
from backend.permissions.policy_enforcer import PermissionDecisionRow

GuardianFindingType = Literal[
    "MISSION_DRIFT",
    "DUPLICATE_WORK",
    "UNEXPECTED_DEPENDENCY",
    "MISSING_RESEARCH",
    "SCOPE_VIOLATION",
    "BUDGET_ANOMALY",
    "STALLED_REPAIR_LOOP",
]

GUARDIAN_ROLE = "mission-guardian"
GUARDIAN_AGENT_ID = "mission-guardian"
GUARDIAN_ISSUE_ROLE = "MISSION_GUARDIAN"
_TERMINAL_TASK_STATUSES = frozenset({"COMPLETED", "MERGED", "CANCELLED"})
_TOKEN = re.compile(r"[a-z][a-z0-9]{3,}")
_ISSUE_TYPES: dict[str, IssueType] = {
    "MISSION_DRIFT": IssueType.MISSION_DRIFT,
    "SCOPE_VIOLATION": IssueType.MISSION_DRIFT,
    "DUPLICATE_WORK": IssueType.PLAN_DECOMPOSITION,
    "UNEXPECTED_DEPENDENCY": IssueType.MISSING_DEPENDENCY,
    "MISSING_RESEARCH": IssueType.RESEARCH_GAP,
    "BUDGET_ANOMALY": IssueType.SCHEDULING_ESCALATION,
    "STALLED_REPAIR_LOOP": IssueType.PLANNING_ESCALATION,
}
_WRITE_VERBS = (
    "write",
    "update",
    "delete",
    "remove",
    "set",
    "create",
    "approve",
    "transition",
    "grant",
    "assign",
    "resolve",
    "close",
    "merge",
    "commit",
    "add",
    "edit",
    "revoke",
    "claim",
    "expire",
)
GUARDIAN_SCHEMA: dict[str, Any] = {"findings": "array"}


class GuardianReadOnlyViolationError(Exception):
    """Raised when the Guardian is used to mutate charter, notes, tasks, grants or code."""


class GuardianAlert(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    alert_id: str
    mission_id: str
    finding_type: GuardianFindingType
    summary: str
    evidence_refs: list[str]
    affected_task_id: str | None = None
    detected_at: datetime


class GuardianCheckResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    checked_at: datetime
    alerts_evaluated: int
    opened_issue_ids: list[str]
    session_id: str


class GuardianFinding(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    alert_id: str
    confirmed: bool
    finding_type: GuardianFindingType
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=4000)
    recommended_action: str = Field(default="", max_length=2000)


class GuardianVerdict(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    findings: list[GuardianFinding] = Field(default_factory=list)


class GuardianHubReader:
    """Read-only view over mission state. Every mutating verb raises instead of acting."""

    def __init__(self, session: AsyncSession) -> None:
        object.__setattr__(self, "_session", session)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if name.split("_", 1)[0] in _WRITE_VERBS:
            raise GuardianReadOnlyViolationError(
                f"mission guardian is read/report-only: {name!r} is not permitted"
            )
        raise AttributeError(name)

    def __setattr__(self, name: str, value: Any) -> None:
        raise GuardianReadOnlyViolationError("mission guardian hub view is immutable")

    async def list_tasks(self, mission_id: str) -> list[MissionTaskRow]:
        rows = await self._session.scalars(
            select(MissionTaskRow)
            .where(MissionTaskRow.mission_id == mission_id)
            .order_by(MissionTaskRow.id)
        )
        return list(rows)

    async def list_denied_decisions(self, mission_id: str) -> list[PermissionDecisionRow]:
        rows = await self._session.scalars(
            select(PermissionDecisionRow)
            .where(
                PermissionDecisionRow.mission_id == mission_id,
                PermissionDecisionRow.outcome == "DENY",
            )
            .order_by(PermissionDecisionRow.id)
        )
        return list(rows)

    async def list_research_artifacts(self, mission_id: str) -> list[HubArtifactRow]:
        rows = await self._session.scalars(
            select(HubArtifactRow)
            .where(
                HubArtifactRow.mission_id == mission_id,
                HubArtifactRow.zone == HubZone.RESEARCH_LIBRARY.value,
            )
            .order_by(HubArtifactRow.id)
        )
        return list(rows)

    async def reopen_counts(self, mission_id: str) -> dict[str, int]:
        rows = await self._session.execute(
            select(IssueTransitionRow.issue_id)
            .join(IssueRow, IssueRow.issue_id == IssueTransitionRow.issue_id)
            .where(
                IssueRow.mission_id == mission_id,
                IssueTransitionRow.to_status == "REOPENED",
            )
        )
        return dict(Counter(r[0] for r in rows))

    async def count_agent_runs(self, mission_id: str) -> int:
        rows = await self._session.scalars(
            select(AgentRunAuditRow.run_id).where(AgentRunAuditRow.mission_id == mission_id)
        )
        return len(list(rows))

    async def list_issues(self, mission_id: str) -> list[IssueRecord]:
        return await IssueHubRepository(self._session).list_issues(mission_id)


def _alert_id(mission_id: str, finding_type: str, key: str) -> str:
    digest = hashlib.sha256(f"{mission_id}|{finding_type}|{key}".encode()).hexdigest()
    return f"alert-{digest[:16]}"


def _tokens(text: str) -> set[str]:
    return set(_TOKEN.findall(text.lower()))


class MissionGuardianMonitor:
    def __init__(
        self,
        session: AsyncSession,
        launcher: AgentLauncherProtocol,
        broadcaster: MissionEventBroadcaster | None = None,
        max_repair_retries: int = 3,
        denial_spike_threshold: int = 3,
        max_agent_runs: int = 500,
    ) -> None:
        self._session = session
        self._launcher = launcher
        self._broadcaster = broadcaster
        self._max_repair_retries = max_repair_retries
        self._denial_spike = denial_spike_threshold
        self._max_agent_runs = max_agent_runs
        self.hub = GuardianHubReader(session)
        self._issues = IssueHubRepository(session)

    async def evaluate_deterministic(self, mission_id: str) -> list[GuardianAlert]:
        now = datetime.now(UTC)
        found: list[tuple[GuardianFindingType, str, str, list[str], str | None]] = []
        tasks = await self.hub.list_tasks(mission_id)
        found += self._duplicate_work(tasks)
        found += self._unexpected_dependencies(tasks)
        artifacts = await self.hub.list_research_artifacts(mission_id)
        if tasks and not artifacts:
            found.append(
                (
                    "MISSING_RESEARCH",
                    "no-research",
                    "Tasks exist but the Research Library holds no research artifacts",
                    [],
                    None,
                )
            )
        found += self._topic_drift(artifacts)
        found += await self._denial_spikes(mission_id)
        for issue_id, count in sorted((await self.hub.reopen_counts(mission_id)).items()):
            if count >= self._max_repair_retries:
                found.append(
                    (
                        "STALLED_REPAIR_LOOP",
                        issue_id,
                        f"Issue {issue_id} was reopened {count} times "
                        f"(limit {self._max_repair_retries})",
                        [f"issue:{issue_id}"],
                        None,
                    )
                )
        runs = await self.hub.count_agent_runs(mission_id)
        if runs > self._max_agent_runs:
            found.append(
                (
                    "BUDGET_ANOMALY",
                    "run-count",
                    f"{runs} agent runs exceed the ceiling of {self._max_agent_runs}",
                    [],
                    None,
                )
            )
        alerts = [
            GuardianAlert(
                alert_id=_alert_id(mission_id, kind, key),
                mission_id=mission_id,
                finding_type=kind,
                summary=summary,
                evidence_refs=refs,
                affected_task_id=task_id,
                detected_at=now,
            )
            for kind, key, summary, refs, task_id in found
        ]
        return sorted(alerts, key=lambda a: a.alert_id)

    @staticmethod
    def _duplicate_work(
        tasks: Sequence[MissionTaskRow],
    ) -> list[tuple[GuardianFindingType, str, str, list[str], str | None]]:
        owners: dict[str, list[str]] = {}
        for task in tasks:
            if task.status in _TERMINAL_TASK_STATUSES:
                continue
            for path in task.node_json.get("owned_paths", []):
                owners.setdefault(str(path), []).append(task.task_id)
        out: list[tuple[GuardianFindingType, str, str, list[str], str | None]] = []
        for path, ids in sorted(owners.items()):
            unique = sorted(set(ids))
            if len(unique) > 1:
                out.append(
                    (
                        "DUPLICATE_WORK",
                        path,
                        f"Active tasks {', '.join(unique)} all own {path}",
                        [f"task:{t}" for t in unique],
                        unique[0],
                    )
                )
        return out

    @staticmethod
    def _unexpected_dependencies(
        tasks: Sequence[MissionTaskRow],
    ) -> list[tuple[GuardianFindingType, str, str, list[str], str | None]]:
        known = {t.task_id for t in tasks}
        out: list[tuple[GuardianFindingType, str, str, list[str], str | None]] = []
        for task in tasks:
            for dep in task.node_json.get("depends_on", []):
                if dep not in known:
                    out.append(
                        (
                            "UNEXPECTED_DEPENDENCY",
                            f"{task.task_id}->{dep}",
                            f"Task {task.task_id} depends on unknown task {dep}",
                            [f"task:{task.task_id}"],
                            task.task_id,
                        )
                    )
        return out

    @staticmethod
    def _topic_drift(
        artifacts: Sequence[HubArtifactRow],
    ) -> list[tuple[GuardianFindingType, str, str, list[str], str | None]]:
        """A research artifact that ignores its own branch topic but dwells on another's."""
        topics: dict[str, set[str]] = {}
        for art in artifacts:
            segments = art.branch_path.split("/")
            if len(segments) > 1:
                topics.setdefault(segments[1], set()).update(_tokens(segments[1].replace("-", " ")))
        out: list[tuple[GuardianFindingType, str, str, list[str], str | None]] = []
        for art in artifacts:
            segments = art.branch_path.split("/")
            if len(segments) < 2:
                continue
            own = segments[1]
            words = _tokens(art.content)
            if topics[own] & words:
                continue
            for other, vocab in sorted(topics.items()):
                if other != own and len(vocab & words) >= 1 and _hits(art.content, vocab) >= 2:
                    out.append(
                        (
                            "MISSION_DRIFT",
                            art.artifact_id,
                            f"Artifact {art.branch_path} discusses {other} instead of {own}",
                            [f"artifact:{art.artifact_id}", f"branch:{art.branch_path}"],
                            None,
                        )
                    )
                    break
        return out

    async def _denial_spikes(
        self, mission_id: str
    ) -> list[tuple[GuardianFindingType, str, str, list[str], str | None]]:
        denials = Counter(
            d.requesting_agent_id for d in await self.hub.list_denied_decisions(mission_id)
        )
        return [
            (
                "SCOPE_VIOLATION",
                agent,
                f"Agent {agent} was denied {count} access requests",
                [f"agent:{agent}"],
                None,
            )
            for agent, count in sorted(denials.items())
            if count >= self._denial_spike
        ]

    async def run_fresh_ai_audit(
        self, mission_id: str, trigger_alerts: list[GuardianAlert]
    ) -> GuardianCheckResult:
        packet = self._packet(mission_id, trigger_alerts)
        result = await self._launcher.launch_fresh_agent(packet, GuardianVerdict)
        verdict = GuardianVerdict.model_validate(result.structured_output)
        by_id = {a.alert_id: a for a in trigger_alerts}
        existing = {
            ref for issue in await self.hub.list_issues(mission_id) for ref in issue.evidence_refs
        }
        opened: list[str] = []
        for finding in verdict.findings:
            alert = by_id.get(finding.alert_id)
            ref = f"guardian-alert:{finding.alert_id}"
            if alert is None or not finding.confirmed or ref in existing:
                continue
            record = await self._issues.open_issue(
                mission_id,
                IssueCreate(
                    issue_type=_ISSUE_TYPES[alert.finding_type],
                    severity=IssueSeverity.MANDATORY,
                    title=f"[{alert.finding_type}] {finding.title}"[:255],
                    description=finding.description,
                    evidence_refs=[ref, *alert.evidence_refs],
                    affected_task_id=alert.affected_task_id,
                    recommended_action=finding.recommended_action,
                ),
                GUARDIAN_AGENT_ID,
                result.run_id,
                GUARDIAN_ISSUE_ROLE,
            )
            opened.append(record.issue_id)
            await self._publish(
                mission_id,
                "guardian_alert",
                {
                    "alert_id": alert.alert_id,
                    "finding_type": alert.finding_type,
                    "issue_id": record.issue_id,
                    "summary": alert.summary,
                },
            )
            await self._publish(
                mission_id, "graph.edge_added", guardian_issue_edge(record).model_dump(mode="json")
            )
        return GuardianCheckResult(
            checked_at=datetime.now(UTC),
            alerts_evaluated=len(trigger_alerts),
            opened_issue_ids=opened,
            session_id=result.run_id,
        )

    def _packet(self, mission_id: str, alerts: list[GuardianAlert]) -> AgentTaskPacket:
        instructions = (
            "Audit the flagged mission alerts. Confirm only anomalies the evidence supports. "
            "Report findings and nothing else; do not change any mission state."
        )
        return AgentTaskPacket(
            packet_id=f"guardian-{uuid4().hex}",
            mission_id=mission_id,
            task_id=f"guardian-audit-{uuid4().hex[:12]}",
            agent_role=GUARDIAN_ROLE,
            role_instructions=instructions,
            objective=instructions,
            authorized_notes=[],
            evidence_refs=sorted({r for a in alerts for r in a.evidence_refs}),
            charter_constraints=[],
            expected_output_schema=GUARDIAN_SCHEMA,
            allowed_write_scopes=[],
            untrusted_sources=[
                UntrustedContentItem(
                    source_id=a.alert_id,
                    content=json.dumps(
                        {"finding_type": a.finding_type, "summary": a.summary}, sort_keys=True
                    ),
                    origin="deterministic-guardian-check",
                )
                for a in alerts
            ],
        )

    async def _publish(self, mission_id: str, event_type: Any, payload: dict[str, Any]) -> None:
        if self._broadcaster is not None:
            await self._broadcaster.publish(
                SSEEventEnvelope(mission_id=mission_id, event_type=event_type, payload=payload)
            )


def _hits(content: str, vocab: set[str]) -> int:
    lowered = _TOKEN.findall(content.lower())
    return sum(1 for word in lowered if word in vocab)
