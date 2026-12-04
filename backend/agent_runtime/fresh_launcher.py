"""The single entry point for running a disposable, fresh-session Kiro Crew agent."""

import re
from collections.abc import Awaitable, Callable
from decimal import Decimal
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
from backend.agent_runtime.role_policy import (
    ALLOW_SESSION_CONTINUATION,
    EXECUTION_MODE,
    ROLES,
    context_policy,
)
from backend.contracts import AgentExecutionResult, AgentTaskPacket, SpawnRunFlags
from backend.settings_engine.provider import RoleBudgetExceededError, RoleSettingsReader

_ROLE_PATTERN = re.compile(r"^[a-z][a-z0-9-]*$")


class AgentFile(BaseModel):
    """The real Kiro Crew agent file format. Unknown keys are refused."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    model: str = Field(min_length=1)
    description: str = Field(min_length=1)
    prompt: str = Field(min_length=1)
    tools: list[str]


class RoleManifest(BaseModel):
    """An agent file joined with the backend-owned role policy."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: str
    display_name: str
    execution_mode: Literal["one_shot_fresh"]
    system_instructions: str = Field(min_length=1)
    context_policy: SpawnRunFlags
    allow_session_continuation: Literal[False]


def load_role_manifest(agents_dir: Path, role: str) -> RoleManifest:
    """Load agents/<role>.json and apply the backend role policy to it."""
    if not _ROLE_PATTERN.fullmatch(role):
        raise SessionIsolationViolationError(f"invalid agent role: {role!r}")
    if role not in ROLES:
        raise FileNotFoundError(f"no role policy registered for {role!r}")
    path = agents_dir / f"{role}.json"
    if not path.is_file():
        raise FileNotFoundError(f"no role manifest registered for {role!r}")
    try:
        agent = AgentFile.model_validate_json(path.read_text(encoding="utf-8"))
    except ValidationError as exc:
        raise SessionIsolationViolationError(f"invalid manifest for {role!r}: {exc}") from exc
    if agent.name != role:
        raise SessionIsolationViolationError(f"manifest role mismatch for {role!r}")
    return RoleManifest(
        role=agent.name,
        display_name=agent.description,
        execution_mode=EXECUTION_MODE,
        system_instructions=agent.prompt,
        context_policy=context_policy(),
        allow_session_continuation=ALLOW_SESSION_CONTINUATION,
    )


class FreshAgentLauncher:
    def __init__(
        self,
        gateway: KiroGatewayClientProtocol,
        agents_dir: Path,
        firewall: ContextFirewall | None = None,
        validator: OutputValidator | None = None,
        settings_reader: RoleSettingsReader | None = None,
    ) -> None:
        if hasattr(gateway, "spawn_continue"):
            raise SessionIsolationViolationError("gateway must not offer session continuation")
        self._gateway = gateway
        self._agents_dir = agents_dir
        self._firewall = firewall or ContextFirewall()
        self._validator = validator or OutputValidator()
        self._settings = settings_reader
        self._retired: set[str] = set()

    @property
    def gateway(self) -> KiroGatewayClientProtocol:
        return self._gateway

    def load_manifest(self, role: str) -> RoleManifest:
        return load_role_manifest(self._agents_dir, role)

    async def launch_fresh_agent(
        self,
        packet: AgentTaskPacket,
        output_model: type[BaseModel] | None = None,
        *,
        spend_reader: Callable[[str, str], Awaitable[Decimal]] | None = None,
    ) -> AgentExecutionResult:
        """Run one fresh agent. `spend_reader` replaces the committed-spend lookup so a caller
        holding an open transaction can count runs it has recorded but not yet committed."""
        manifest = self.load_manifest(packet.agent_role)
        envelope = self._firewall.build_envelope(packet)
        model: str | None = None
        timeout_seconds: float | None = None
        if self._settings is not None:
            effective = await self._settings.effective(manifest.role)
            read_spend = spend_reader or self._settings.role_spend_usd
            spent = await read_spend(packet.mission_id, manifest.role)
            if spent >= effective.budget_ceiling_usd:
                raise RoleBudgetExceededError(manifest.role, spent, effective.budget_ceiling_usd)
            model, timeout_seconds = effective.model, effective.timeout_seconds
        request = KiroSpawnRequest(
            role=manifest.role,
            packet_id=packet.packet_id,
            system_prompt=f"{manifest.system_instructions}\n\n{envelope.system_prompt}",
            task_payload_json=envelope.task_payload_json,
            model=model,
            timeout_seconds=timeout_seconds,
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
            credits=raw.credits,
        )
