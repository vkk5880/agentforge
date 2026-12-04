"""Time-Machine replay: re-run recorded mission steps through real validation, hub, passports.

The engine reads an explicit fixture file, never launches a live session and never opens a
network connection. Parity is proven by comparing canonical step digests.
"""

import hashlib
import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agent_runtime import OutputValidator
from backend.contracts import AgentTaskPacket, SpawnRunFlags
from backend.contracts.permissions import normalize_branch_path
from backend.db.models import MissionRow
from backend.knowledge_hub import HubArtifactWrite, KnowledgeHubRepository
from backend.monitoring.agent_passport import PassportService, scrub
from backend.monitoring.cost_tracker import CostTracker, ModelRateCard
from backend.monitoring.events import EventType, MissionEventBroadcaster, SSEEventEnvelope


class ExternalCallBlockedError(Exception):
    """A live gateway or external tool call was attempted during an offline replay."""


class ReplayFixtureNotFoundError(LookupError):
    pass


class OfflineTransportGuard:
    """Stands in for every live transport during a replay and refuses all of them."""

    def __init__(self) -> None:
        self.external_calls_made = 0
        self.blocked_attempts = 0

    async def launch_fresh_agent(self, *_: Any, **__: Any) -> Any:
        self.blocked_attempts += 1
        raise ExternalCallBlockedError("live agent launch is blocked during offline replay")

    async def spawn_run(self, *_: Any, **__: Any) -> Any:
        self.blocked_attempts += 1
        raise ExternalCallBlockedError("live gateway access is blocked during offline replay")

    async def fetch(self, *_: Any, **__: Any) -> Any:
        self.blocked_attempts += 1
        raise ExternalCallBlockedError("external tool access is blocked during offline replay")


class RecordedHubWrite(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    zone: str
    branch_path: str
    content: str
    author_agent_id: str
    author_role: str


class RecordedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    event_type: EventType
    payload: dict[str, Any] = Field(default_factory=dict)


class RecordedPassport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    packet_sha256: str
    grant_ids: list[str] = Field(default_factory=list)
    tools_invoked: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    started_at: datetime
    completed_at: datetime
    status: str = "COMPLETED"
    policy_decisions: list[str] = Field(default_factory=list)
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)


class RecordedStep(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    step_id: str
    agent_role: str
    task_id: str
    session_id: str
    objective: str
    expected_output_schema: dict[str, Any] = Field(default_factory=dict)
    allowed_write_scopes: list[str] = Field(default_factory=list)
    recorded_output: dict[str, Any]
    hub_writes: list[RecordedHubWrite] = Field(default_factory=list)
    events: list[RecordedEvent] = Field(default_factory=list)
    passport: RecordedPassport


class RecordedRunFixture(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    fixture_id: str
    title: str
    rate_card: ModelRateCard
    budget_ceiling_usd: Decimal
    expected_trace_digest: str
    steps: list[RecordedStep] = Field(min_length=1)


class ReplaySessionResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    fixture_id: str
    replayed_mission_id: str
    step_count: int
    trace_digest_match: bool
    external_calls_made: int
    total_cost_usd: Decimal


def _write_trace(zone: str, branch_path: str, sha256: str) -> dict[str, str]:
    return {"zone": zone, "branch_path": branch_path, "sha256": sha256}


def _step_trace(
    step: RecordedStep, output: dict[str, Any], writes: list[dict[str, str]]
) -> dict[str, Any]:
    return {
        "step_id": step.step_id,
        "agent_role": step.agent_role,
        "task_id": step.task_id,
        "session_id": step.session_id,
        "output": output,
        "hub_writes": writes,
        "events": [{"type": e.event_type, "payload": e.payload} for e in step.events],
    }


def _digest(parts: list[dict[str, Any]]) -> str:
    payload = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _passport_trace(fixture: RecordedRunFixture, step: RecordedStep) -> dict[str, Any]:
    p = step.passport
    cost = CostTracker.price(p.prompt_tokens, p.completion_tokens, fixture.rate_card)
    return {
        "packet_sha256": p.packet_sha256,
        "grant_ids": [scrub(v) for v in p.grant_ids],
        "tools_invoked": [scrub(v) for v in p.tools_invoked],
        "evidence_refs": [scrub(v) for v in p.evidence_refs],
        "started_at": p.started_at.isoformat(),
        "completed_at": p.completed_at.isoformat(),
        "status": p.status,
        "policy_decisions": [scrub(v) for v in p.policy_decisions],
        "tokens": [p.prompt_tokens, p.completion_tokens],
        "cost_usd": str(cost),
    }


def compute_trace_digest(fixture: RecordedRunFixture) -> str:
    """Canonical digest of what a faithful replay of this fixture must reproduce."""
    parts = []
    for step in fixture.steps:
        output = {
            "summary": step.recorded_output.get("summary"),
            "structured_output": step.recorded_output.get("structured_output"),
            "artifacts_written": step.recorded_output.get("artifacts_written", []),
            "outstanding_items": step.recorded_output.get("outstanding_items", []),
        }
        writes = [
            _write_trace(
                w.zone,
                normalize_branch_path(w.branch_path),
                hashlib.sha256(w.content.encode("utf-8")).hexdigest(),
            )
            for w in step.hub_writes
        ]
        trace = _step_trace(step, output, writes)
        trace["passport"] = _passport_trace(fixture, step)
        parts.append(trace)
    return _digest(parts)


def load_fixture(fixture_id: str, fixture_path: Path) -> RecordedRunFixture:
    try:
        document = json.loads(fixture_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReplayFixtureNotFoundError(f"fixture store unreadable: {exc}") from exc
    entries = document.get("fixtures", []) if isinstance(document, dict) else []
    for entry in entries:
        if isinstance(entry, dict) and entry.get("fixture_id") == fixture_id:
            return RecordedRunFixture.model_validate(entry)
    raise ReplayFixtureNotFoundError(f"fixture {fixture_id!r} not found")


class ReplayEngine:
    def __init__(
        self, session: AsyncSession, broadcaster: MissionEventBroadcaster | None = None
    ) -> None:
        self._session = session
        self._broadcaster = broadcaster
        self._validator = OutputValidator()
        self.guard = OfflineTransportGuard()

    async def replay_mission(self, fixture_id: str, fixture_path: Path) -> ReplaySessionResult:
        fixture = load_fixture(fixture_id, fixture_path)
        mission_id = await self._new_mission(fixture)
        hub = KnowledgeHubRepository(self._session)
        passports = PassportService(
            self._session, fixture.rate_card, fixture.budget_ceiling_usd, self._broadcaster
        )
        parts: list[dict[str, Any]] = []
        total = Decimal(0)
        for step in fixture.steps:
            packet = AgentTaskPacket(
                packet_id=f"replay-{step.step_id}",
                mission_id=mission_id,
                task_id=step.task_id,
                agent_role=step.agent_role,
                role_instructions=step.objective,
                objective=step.objective,
                authorized_notes=[],
                evidence_refs=list(step.passport.evidence_refs),
                charter_constraints=[],
                expected_output_schema=dict(step.expected_output_schema),
                allowed_write_scopes=list(step.allowed_write_scopes),
                untrusted_sources=[],
            )
            result = self._validator.validate_result(
                packet,
                step.recorded_output,
                run_id=step.session_id,
                spawn_flags=SpawnRunFlags(),
                session_terminated=True,
            )
            writes: list[dict[str, str]] = []
            for write in step.hub_writes:
                record = await hub.write_artifact(
                    mission_id,
                    write.zone,
                    write.branch_path,
                    HubArtifactWrite(content=write.content),
                    write.author_agent_id,
                    write.author_role,
                )
                writes.append(_write_trace(record.zone, record.branch_path, record.sha256_digest))
            for recorded in step.events:
                await self._publish(mission_id, recorded)
            p = step.passport
            passport = await passports.record_passport(
                mission_id,
                step.session_id,
                step.agent_role,
                step.task_id,
                p.packet_sha256,
                p.grant_ids,
                p.tools_invoked,
                p.evidence_refs,
                p.started_at,
                p.completed_at,
                p.status,
                p.policy_decisions,
                p.prompt_tokens,
                p.completion_tokens,
            )
            total += passport.cost_usd
            output = {
                "summary": result.summary,
                "structured_output": result.structured_output,
                "artifacts_written": result.artifacts_written,
                "outstanding_items": result.outstanding_items,
            }
            trace = _step_trace(step, output, writes)
            trace["passport"] = {
                "packet_sha256": passport.packet_sha256,
                "grant_ids": passport.grant_ids,
                "tools_invoked": passport.tools_invoked,
                "evidence_refs": passport.evidence_refs,
                "started_at": passport.started_at.isoformat(),
                "completed_at": passport.completed_at.isoformat(),
                "status": passport.status,
                "policy_decisions": passport.policy_decisions,
                "tokens": [p.prompt_tokens, p.completion_tokens],
                "cost_usd": str(passport.cost_usd),
            }
            parts.append(trace)
        return ReplaySessionResult(
            fixture_id=fixture.fixture_id,
            replayed_mission_id=mission_id,
            step_count=len(fixture.steps),
            trace_digest_match=_digest(parts) == fixture.expected_trace_digest,
            external_calls_made=self.guard.external_calls_made,
            total_cost_usd=total,
        )

    async def _new_mission(self, fixture: RecordedRunFixture) -> str:
        prefix = f"replay-{fixture.fixture_id}"
        count = await self._session.scalar(
            select(func.count())
            .select_from(MissionRow)
            .where(MissionRow.mission_id.like(f"{prefix}%"))
        )
        mission_id = prefix if not count else f"{prefix}-{int(count) + 1}"
        self._session.add(
            MissionRow(
                mission_id=mission_id,
                title=fixture.title,
                raw_request=f"Offline replay of recorded mission {fixture.fixture_id}",
                constraints_json=[],
                stage="COMPLETED",
            )
        )
        await self._session.flush()
        return mission_id

    async def _publish(self, mission_id: str, recorded: RecordedEvent) -> None:
        if self._broadcaster is not None:
            await self._broadcaster.publish(
                SSEEventEnvelope(
                    mission_id=mission_id,
                    event_type=recorded.event_type,
                    payload=dict(recorded.payload),
                )
            )
