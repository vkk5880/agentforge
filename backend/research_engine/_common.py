"""Shared plumbing for research services: fresh-role launches, scoped grants, Hub JSON access."""

import json
import re
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts import (
    AgentExecutionResult,
    AgentTaskPacket,
    AuthorizedNoteSlice,
    UntrustedContentItem,
)
from backend.contracts.permissions import (
    AccessAction,
    AccessCheckRequest,
    AgentRole,
    CapabilityGrantCreate,
    HubZone,
)
from backend.knowledge_hub import (
    AgentCompletionLog,
    AgentLogService,
    CapabilityACLEngine,
    HubArtifactRecord,
    HubArtifactWrite,
    KnowledgeHubRepository,
)
from backend.mission_engine.controller import AgentLauncherProtocol

ISSUER = "research-engine"
CHARTER_PATH = "charter"
RESEARCH = HubZone.RESEARCH_LIBRARY


class ImplementationDecisionError(ValueError):
    """A research output tried to make architectural or code-level implementation decisions."""


_IMPLEMENTATION_MARKERS = re.compile(
    r"```|\bCREATE\s+TABLE\b|\bdef\s+\w+\s*\(|\bclass\s+\w+\s*[(:]|^\s*import\s+\w+"
    r"|\bfinal\s+architecture\b|\barchitecture\s+decision\b|\bwe\s+will\s+implement\b",
    re.IGNORECASE | re.MULTILINE,
)


def reject_implementation_decisions(*texts: str) -> None:
    for text in texts:
        if _IMPLEMENTATION_MARKERS.search(text):
            raise ImplementationDecisionError(
                "research output contains architectural or code-level implementation decisions"
            )


def mode_tag(mode: str) -> str:
    return f"[mode:{mode}]"


def clamp(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


async def launch_role(
    launcher: AgentLauncherProtocol,
    *,
    role: str,
    mode: str,
    mission_id: str,
    task_id: str,
    instructions: str,
    objective: str,
    schema: Mapping[str, str],
    output_model: type[BaseModel],
    notes: Iterable[AuthorizedNoteSlice] = (),
    constraints: Iterable[str] = (),
    untrusted: Iterable[UntrustedContentItem] = (),
) -> AgentExecutionResult:
    """One disposable run. The agent writes nothing itself: allowed_write_scopes is empty."""
    packet = AgentTaskPacket(
        packet_id=f"{mode}-{uuid4().hex}",
        mission_id=mission_id,
        task_id=task_id,
        agent_role=role,
        role_instructions=instructions,
        objective=f"{mode_tag(mode)} {objective}",
        authorized_notes=list(notes),
        evidence_refs=[],
        charter_constraints=list(constraints),
        expected_output_schema=dict(schema),
        allowed_write_scopes=[],
        untrusted_sources=list(untrusted),
    )
    return await launcher.launch_fresh_agent(packet, output_model)


class ScopedAccess:
    """A backend-enforced identity for one run, authorized by a task-scoped grant."""

    def __init__(
        self,
        acl: CapabilityACLEngine,
        mission_id: str,
        agent_id: str,
        run_id: str,
        task_id: str,
        role: AgentRole,
        grant_id: str | None,
    ) -> None:
        self._acl = acl
        self.mission_id = mission_id
        self.agent_id = agent_id
        self.run_id = run_id
        self.task_id = task_id
        self.role = role
        self.grant_id = grant_id

    async def require(self, action: AccessAction, zone: HubZone, path: str) -> None:
        await self._acl.enforce_access(
            AccessCheckRequest(
                mission_id=self.mission_id,
                agent_id=self.agent_id,
                agent_run_id=self.run_id,
                role=self.role,
                action=action,
                zone=zone,
                branch_path=path,
                assigned_branch=None,
                task_id=self.task_id,
            )
        )


@asynccontextmanager
async def scoped_access(
    session: AsyncSession,
    mission_id: str,
    *,
    role: AgentRole,
    name: str,
    task_id: str,
    read: Iterable[str] = (),
    write: Iterable[str] = (),
) -> AsyncIterator[ScopedAccess]:
    """Mint a task-scoped grant for the block and always revoke it afterwards."""
    acl = CapabilityACLEngine(session)
    run_id = uuid4().hex
    agent_id = f"{name}-{run_id[:12]}"
    read_prefixes, write_prefixes = list(read), list(write)
    grant_id: str | None = None
    if read_prefixes or write_prefixes:
        grant = await acl.issue_grant(
            CapabilityGrantCreate(
                mission_id=mission_id,
                agent_id=agent_id,
                agent_run_id=run_id,
                task_id=task_id,
                read_prefixes=read_prefixes,
                write_prefixes=write_prefixes,
                expires_after_task=True,
            ),
            issued_by=ISSUER,
        )
        grant_id = grant.grant_id
    try:
        yield ScopedAccess(acl, mission_id, agent_id, run_id, task_id, role, grant_id)
    finally:
        if grant_id is not None:
            await acl.expire_task_grants(mission_id, task_id, run_id)


async def write_json(
    session: AsyncSession,
    access: ScopedAccess,
    zone: HubZone,
    path: str,
    payload: BaseModel | dict[str, Any],
    title: str = "",
) -> HubArtifactRecord:
    await access.require(AccessAction.WRITE, zone, path)
    data = payload.model_dump(mode="json") if isinstance(payload, BaseModel) else payload
    return await KnowledgeHubRepository(session).write_artifact(
        access.mission_id,
        zone.value,
        path,
        HubArtifactWrite(content=json.dumps(data, sort_keys=True, ensure_ascii=False), title=title),
        access.agent_id,
        access.role.value,
    )


async def read_artifact(
    session: AsyncSession, access: ScopedAccess, zone: HubZone, path: str
) -> HubArtifactRecord:
    await access.require(AccessAction.READ, zone, path)
    record = await KnowledgeHubRepository(session).read_artifact(
        access.mission_id, zone.value, path
    )
    if record is None:
        raise LookupError(f"no hub artifact at {zone.value}:{path}")
    return record


def note_of(record: HubArtifactRecord) -> AuthorizedNoteSlice:
    return AuthorizedNoteSlice(
        note_id=record.artifact_id, path=record.branch_path, content=record.content
    )


async def log_completion(
    session: AsyncSession,
    access: ScopedAccess,
    *,
    summary: str,
    outputs: list[str],
    outstanding: list[str] | None = None,
    status: str = "COMPLETED",
    next_step: str = "",
) -> None:
    await access.require(AccessAction.WRITE, HubZone.AGENT_LOGS, f"logs/{access.task_id}")
    await AgentLogService(session).append_completion_log(
        AgentCompletionLog(
            mission_id=access.mission_id,
            agent_id=access.agent_id,
            task_id=access.task_id,
            role=access.role.value,
            status=status,
            completed_summary=clamp(summary, 2000) or "completed",
            output_paths=outputs,
            outstanding_items=outstanding or [],
            next_step=next_step,
        )
    )


async def charter_context(
    session: AsyncSession, mission_id: str
) -> tuple[list[str], list[AuthorizedNoteSlice]]:
    """Charter constraints and the charter note, read from the Mission Charter zone."""
    record = await KnowledgeHubRepository(session).read_artifact(
        mission_id, HubZone.MISSION_CHARTER.value, CHARTER_PATH
    )
    if record is None:
        return [], []
    try:
        data = json.loads(record.content)
    except ValueError:
        return [], [note_of(record)]
    values = data.get("constraints") if isinstance(data, dict) else None
    constraints = [str(v) for v in values] if isinstance(values, list) else []
    return constraints, [note_of(record)]
