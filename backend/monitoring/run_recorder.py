"""Records every real agent run: audit row, immutable passport, Decimal cost and graph event."""

import hashlib
import json
from datetime import datetime
from decimal import Decimal
from math import ceil
from typing import TYPE_CHECKING

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts import AgentExecutionResult, AgentTaskPacket
from backend.contracts.graph import map_run_status, run_node_id
from backend.db.models import AgentRunAuditRow, utcnow
from backend.monitoring.agent_passport import PassportService
from backend.monitoring.cost_tracker import ModelRateCard
from backend.monitoring.events import MissionEventBroadcaster, publish_session_event
from backend.settings_engine.reader import role_spend

if TYPE_CHECKING:
    from backend.agent_runtime import FreshAgentLauncher, RoleManifest

_CHARS_PER_TOKEN = 4
COST_FROM_CREDITS = "cost:gateway_credits"
COST_ESTIMATED = "cost:estimated_from_characters"


def estimate_tokens(text: str) -> int:
    return ceil(len(text) / _CHARS_PER_TOKEN)


async def record_audit_row(session: AsyncSession, result: AgentExecutionResult) -> None:
    """Persist the audit row of one run and publish its graph node update."""
    audit = AgentRunAuditRow(
        run_id=result.run_id,
        packet_id=result.packet_id,
        mission_id=result.mission_id,
        task_id=result.task_id,
        agent_role=result.agent_role,
        session_id=result.run_id,
        status=result.status.value,
        summary=result.summary,
        spawn_flags_json=result.spawn_flags.model_dump(),
        session_terminated=result.session_terminated,
    )
    session.add(audit)
    await session.flush()
    await publish_session_event(
        session,
        result.mission_id,
        "graph.node_updated",
        {
            "id": run_node_id(audit.run_id),
            "kind": "run",
            "role": audit.agent_role,
            "status": map_run_status(audit.status),
            "task_id": audit.task_id,
        },
    )


class RunRecorder:
    """Writes the records of one finished run into the request session."""

    def __init__(
        self, session: AsyncSession, rate_card: ModelRateCard, usd_per_credit: Decimal | None
    ) -> None:
        self._session = session
        self._rate_card = rate_card
        self._usd_per_credit = usd_per_credit

    async def role_spend_usd(self, mission_id: str, role: str) -> Decimal:
        """Role spend read through the request session, so earlier runs of this request count."""
        return await role_spend(self._session, mission_id, role)

    async def record(
        self,
        packet: AgentTaskPacket,
        result: AgentExecutionResult,
        started_at: datetime,
        completed_at: datetime,
    ) -> None:
        if await self._session.get(AgentRunAuditRow, result.run_id) is None:
            await record_audit_row(self._session, result)
        broadcaster = self._session.info.get("broadcaster")
        service = PassportService(
            self._session,
            self._rate_card,
            broadcaster=broadcaster if isinstance(broadcaster, MissionEventBroadcaster) else None,
        )
        prompt_tokens = 0
        completion_tokens = 0
        cost: Decimal | None = None
        if result.credits is not None and self._usd_per_credit is not None:
            cost = result.credits * self._usd_per_credit
            basis = COST_FROM_CREDITS
        else:
            prompt_tokens = estimate_tokens(packet.model_dump_json())
            completion_tokens = estimate_tokens(
                json.dumps(result.structured_output, sort_keys=True, default=str) + result.summary
            )
            basis = COST_ESTIMATED
        await service.record_passport(
            mission_id=result.mission_id,
            session_id=result.run_id,
            agent_role=result.agent_role,
            task_id=result.task_id,
            packet_sha256=hashlib.sha256(packet.model_dump_json().encode("utf-8")).hexdigest(),
            grant_ids=[n.note_id for n in packet.authorized_notes],
            tools_invoked=[],
            evidence_refs=list(result.artifacts_written),
            started_at=started_at,
            completed_at=completed_at,
            status=result.status.value,
            policy_decisions=[basis],
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost,
        )


class RecordingLauncher:
    """Wraps the shared fresh launcher so every run is recorded in the caller's session."""

    def __init__(self, inner: "FreshAgentLauncher", recorder: RunRecorder) -> None:
        self._inner = inner
        self._recorder = recorder

    @property
    def gateway(self) -> object:
        return self._inner.gateway

    def load_manifest(self, role: str) -> "RoleManifest":
        return self._inner.load_manifest(role)

    async def launch_fresh_agent(
        self, packet: AgentTaskPacket, output_model: type[BaseModel] | None = None
    ) -> AgentExecutionResult:
        started_at = utcnow()
        result = await self._inner.launch_fresh_agent(
            packet, output_model, spend_reader=self._recorder.role_spend_usd
        )
        await self._recorder.record(packet, result, started_at, utcnow())
        return result
