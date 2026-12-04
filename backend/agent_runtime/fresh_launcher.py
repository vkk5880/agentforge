"""The single entry point for running a disposable, fresh-session Kiro Crew agent."""

import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from backend.agent_runtime.context_firewall import ContextFirewall
from backend.agent_runtime.kiro_bridge import (
    KiroGatewayClientProtocol,
    KiroSpawnRequest,
    SessionIsolationViolationError,
)
from backend.agent_runtime.output_validator import OutputValidator
from backend.contracts import AgentExecutionResult, AgentTaskPacket, SpawnRunFlags

_ROLE_PATTERN = re.compile(r"^[a-z][a-z0-9-]*$")


class RoleManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    role: str
    display_name: str = Field(alias="displayName")
    execution_mode: Literal["one_shot_fresh"] = Field(alias="executionMode")
    system_instructions: str = Field(alias="systemInstructions", min_length=1)
    context_policy: SpawnRunFlags = Field(alias="contextPolicy")
    allow_session_continuation: Literal[False] = Field(alias="allowSessionContinuation")


class FreshAgentLauncher:
    def __init__(
        self,
        gateway: KiroGatewayClientProtocol,
        agents_dir: Path,
        firewall: ContextFirewall | None = None,
        validator: OutputValidator | None = None,
    ) -> None:
        if hasattr(gateway, "spawn_continue"):
            raise SessionIsolationViolationError("gateway must not offer session continuation")
        self._gateway = gateway
        self._agents_dir = agents_dir
        self._firewall = firewall or ContextFirewall()
        self._validator = validator or OutputValidator()
        self._retired: set[str] = set()

    @property
    def gateway(self) -> KiroGatewayClientProtocol:
        return self._gateway

    def load_manifest(self, role: str) -> RoleManifest:
        if not _ROLE_PATTERN.fullmatch(role):
            raise SessionIsolationViolationError(f"invalid agent role: {role!r}")
        path = self._agents_dir / f"{role}.json"
        if not path.is_file():
            raise FileNotFoundError(f"no role manifest registered for {role!r}")
        try:
            manifest = RoleManifest.model_validate_json(path.read_text(encoding="utf-8"))
        except ValidationError as exc:
            raise SessionIsolationViolationError(f"invalid manifest for {role!r}: {exc}") from exc
        if manifest.role != role:
            raise SessionIsolationViolationError(f"manifest role mismatch for {role!r}")
        return manifest

    async def launch_fresh_agent(
        self, packet: AgentTaskPacket, output_model: type[BaseModel] | None = None
    ) -> AgentExecutionResult:
        manifest = self.load_manifest(packet.agent_role)
        envelope = self._firewall.build_envelope(packet)
        request = KiroSpawnRequest(
            role=manifest.role,
            packet_id=packet.packet_id,
            system_prompt=f"{manifest.system_instructions}\n\n{envelope.system_prompt}",
            task_payload_json=envelope.task_payload_json,
        )
        raw = await self._gateway.spawn_run(request)
        try:
            if raw.session_id in self._retired:
                raise SessionIsolationViolationError(
                    f"gateway reused retired session {raw.session_id!r}"
                )
        finally:
            await self._gateway.terminate_session(raw.session_id)
            self._retired.add(raw.session_id)
        return self._validator.validate_result(
            packet,
            raw.output,
            run_id=raw.run_id,
            spawn_flags=SpawnRunFlags(),
            session_terminated=True,
            output_model=output_model,
        )
