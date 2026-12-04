"""Runs a fresh Permission Agent session per request and hands its proposal to the enforcer."""

import json
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts import AgentTaskPacket, AuthorizedNoteSlice, UntrustedContentItem
from backend.contracts.permissions import (
    HubZone,
    PermissionDecisionRecord,
    PermissionOutcome,
    PermissionRequest,
)
from backend.knowledge_hub import KnowledgeHubRepository, SummaryNoteService
from backend.mission_engine.controller import AgentLauncherProtocol
from backend.permissions.policy_enforcer import BackendPolicyEnforcer

PERMISSION_SCHEMA = {
    "outcome": "string",
    "rationale": "string",
    "approved_read_prefixes": "array",
    "approved_write_prefixes": "array",
}
_INSTRUCTIONS = (
    "Review one out-of-scope hub access request. Approve only the smallest task-relevant path, "
    "prefer an existing summary note when raw access is unnecessary, and deny anything "
    "sensitive. Always give an actionable rationale."
)


class PermissionAgentProposal(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    outcome: PermissionOutcome
    rationale: str = ""
    alternative_summary_path: str | None = None
    approved_read_prefixes: list[str] = Field(default_factory=list)
    approved_write_prefixes: list[str] = Field(default_factory=list)


class PermissionReviewService:
    def __init__(
        self,
        session: AsyncSession,
        launcher: AgentLauncherProtocol,
        enforcer: BackendPolicyEnforcer | None = None,
    ) -> None:
        self._launcher = launcher
        self._enforcer = enforcer or BackendPolicyEnforcer(session)
        self._hub = KnowledgeHubRepository(session)
        self._notes = SummaryNoteService(session)

    async def evaluate_request(
        self, mission_id: str, request: PermissionRequest
    ) -> PermissionDecisionRecord:
        packet = await self._build_packet(mission_id, request)
        result = await self._launcher.launch_fresh_agent(packet, PermissionAgentProposal)
        proposal = PermissionAgentProposal.model_validate(result.structured_output)
        agent_decision = PermissionDecisionRecord(
            decision_id=uuid4().hex,
            request_id=request.request_id,
            outcome=proposal.outcome.value,
            rationale=proposal.rationale,
            alternative_summary_path=proposal.alternative_summary_path,
            session_run_id=result.run_id,
            approved_read_prefixes=proposal.approved_read_prefixes,
            approved_write_prefixes=proposal.approved_write_prefixes,
        )
        return await self._enforcer.validate_and_apply(mission_id, request, agent_decision)

    async def list_decisions(self, mission_id: str) -> list[PermissionDecisionRecord]:
        return await self._enforcer.list_decisions(mission_id)

    async def _build_packet(self, mission_id: str, request: PermissionRequest) -> AgentTaskPacket:
        constraints = await self._charter_constraints(mission_id)
        notes = [
            AuthorizedNoteSlice(
                note_id=n.note_id,
                path=n.branch_path,
                content=n.summary,
            )
            for n in await self._notes.get_summaries(mission_id)
        ]
        facts = {
            "request_id": request.request_id,
            "requesting_role": request.requesting_role.value,
            "task_id": request.task_id,
            "zone": request.zone.value,
            "requested_path": request.requested_path,
            "action": request.action.value,
        }
        return AgentTaskPacket(
            packet_id=f"perm-{uuid4().hex}",
            mission_id=mission_id,
            task_id=f"permission-{request.request_id}",
            agent_role="permission-agent",
            role_instructions=_INSTRUCTIONS,
            objective=f"{_INSTRUCTIONS}\n\nRequest facts:\n{json.dumps(facts, sort_keys=True)}",
            authorized_notes=notes,
            evidence_refs=[],
            charter_constraints=constraints,
            expected_output_schema=dict(PERMISSION_SCHEMA),
            allowed_write_scopes=[],
            untrusted_sources=[
                UntrustedContentItem(
                    source_id=f"requester-reason-{request.request_id}",
                    content=request.reason,
                    origin=request.requesting_agent_id,
                )
            ],
        )

    async def _charter_constraints(self, mission_id: str) -> list[str]:
        charter = await self._hub.read_artifact(
            mission_id, HubZone.MISSION_CHARTER.value, "charter"
        )
        if charter is None:
            return []
        try:
            data = json.loads(charter.content)
        except ValueError:
            return []
        values = data.get("constraints") if isinstance(data, dict) else None
        return [str(v) for v in values] if isinstance(values, list) else []
