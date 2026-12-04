"""Thin MCP adapter over the AgentForge backend services and capability gates.

Every tool reuses the same service layer as the REST API. This module holds no state machine,
no SQL and no write path of its own.
"""

import asyncio
from collections import Counter
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.agent_runtime import FreshAgentLauncher, HttpKiroGatewayClient
from backend.config import Settings, get_settings
from backend.contracts import MissionCreateRequest, MissionRecordResponse
from backend.contracts.issues import IssueRecord, IssueSeverity, IssueStatus
from backend.contracts.permissions import AccessAction, AccessCheckRequest, AgentRole, HubZone
from backend.db import (
    configure_session_factory,
    create_db_engine,
    create_session_factory,
    init_db,
)
from backend.issue_hub import IssueHubRepository
from backend.knowledge_hub import CapabilityACLEngine, PermissionDeniedError
from backend.mission_engine import MissionController, MissionNotFoundError
from backend.mission_engine.controller import AgentLauncherProtocol
from backend.monitoring import CostTracker, ModelRateCard, PassportService

SERVER_NAME = "agentforge-mission-intelligence"
MAX_OBJECTIVE_CHARS = 4000
MAX_CONSTRAINTS = 20
MIN_LIMIT = 1
MAX_LIMIT = 100
_CLOSED = frozenset({IssueStatus.RESOLVED, IssueStatus.WAIVED})
# MCP callers are observers: they read through the same gate as the monitor-only guardian.
_MCP_AGENT_ID = "mcp-observer"
_MCP_RUN_ID = "mcp-session"


class AgentForgeMCPTools:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        launcher: AgentLauncherProtocol,
        settings: Settings,
    ) -> None:
        self._sessions = session_factory
        self._launcher = launcher
        self._settings = settings

    async def list_missions(
        self, status_filter: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        self._check_limit(limit)
        async with self._sessions() as session:
            missions = await self._controller(session).list_missions()
        rows = [m for m in missions if status_filter is None or m.stage.value == status_filter]
        rows.sort(key=lambda m: (m.created_at, m.mission_id))
        return [self._summary(m) for m in rows[:limit]]

    async def start_mission(
        self, objective: str, constraints: list[str] | None = None
    ) -> dict[str, Any]:
        text = objective.strip()
        if not text:
            raise ToolError("objective must not be empty")
        if len(text) > MAX_OBJECTIVE_CHARS:
            raise ToolError(f"objective exceeds {MAX_OBJECTIVE_CHARS} characters")
        items = constraints or []
        if len(items) > MAX_CONSTRAINTS:
            raise ToolError(f"at most {MAX_CONSTRAINTS} constraints are allowed")
        try:
            request = MissionCreateRequest(
                title=text.splitlines()[0][:80],
                raw_request=text,
                constraints=[c.strip() for c in items],
            )
        except ValidationError as exc:
            raise ToolError(f"invalid mission request: {exc.errors()[0]['msg']}") from exc
        async with self._sessions() as session:
            try:
                record = await self._controller(session).create_mission(request)
                await session.commit()
            except Exception:
                await session.rollback()
                raise
        return {
            "mission_id": record.mission_id,
            "stage": record.stage.value,
            "charter_status": self._charter_status(record),
        }

    async def get_mission_trace(self, mission_id: str) -> dict[str, Any]:
        async with self._sessions() as session:
            record = await self._mission(session, mission_id)
            passports = await PassportService(session, self._rate_card()).list_passports(mission_id)
            issues = await IssueHubRepository(session).list_issues(mission_id)
            cost = await CostTracker(session).summarize(
                mission_id, self._settings.budget_ceiling_usd
            )
        by_status = Counter(i.status.value for i in issues)
        return {
            "mission_id": mission_id,
            "stage": record.stage.value,
            "passports": [
                p.model_dump(mode="json", exclude={"grant_ids", "policy_decisions"})
                for p in passports
            ],
            "issues_summary": {
                "total": len(issues),
                "open": sum(1 for i in issues if i.status not in _CLOSED),
                "by_status": dict(sorted(by_status.items())),
            },
            "cost_summary": cost.model_dump(mode="json"),
        }

    async def list_open_issues(
        self, mission_id: str, mandatory_only: bool = False
    ) -> list[dict[str, Any]]:
        async with self._sessions() as session:
            await self._mission(session, mission_id)
            issues = await IssueHubRepository(session).list_issues(
                mission_id,
                severity=IssueSeverity.MANDATORY if mandatory_only else None,
            )
        return [self._issue(i) for i in issues if i.status not in _CLOSED]

    def _controller(self, session: AsyncSession) -> MissionController:
        return MissionController(session, self._launcher, self._settings.max_clarification_rounds)

    async def _mission(self, session: AsyncSession, mission_id: str) -> MissionRecordResponse:
        try:
            record = await self._controller(session).get_mission(mission_id)
        except MissionNotFoundError as exc:
            raise ToolError(f"mission {mission_id!r} not found") from exc
        try:
            await CapabilityACLEngine(session).enforce_access(
                AccessCheckRequest(
                    mission_id=mission_id,
                    agent_id=_MCP_AGENT_ID,
                    agent_run_id=_MCP_RUN_ID,
                    role=AgentRole.MISSION_GUARDIAN,
                    action=AccessAction.READ,
                    zone=HubZone.MISSION_CHARTER,
                    branch_path="charter",
                )
            )
        except PermissionDeniedError as exc:
            raise ToolError(f"access denied: {exc}") from exc
        return record

    def _rate_card(self) -> ModelRateCard:
        return ModelRateCard(
            prompt_usd_per_1k=self._settings.prompt_usd_per_1k,
            completion_usd_per_1k=self._settings.completion_usd_per_1k,
        )

    @staticmethod
    def _check_limit(limit: int) -> None:
        if not MIN_LIMIT <= limit <= MAX_LIMIT:
            raise ToolError(f"limit must be between {MIN_LIMIT} and {MAX_LIMIT}")

    @staticmethod
    def _charter_status(record: MissionRecordResponse) -> str:
        if record.charter is None:
            return "NONE"
        return "APPROVED" if record.charter.approved_at is not None else "DRAFT"

    @classmethod
    def _summary(cls, record: MissionRecordResponse) -> dict[str, Any]:
        return {
            "mission_id": record.mission_id,
            "title": record.title,
            "stage": record.stage.value,
            "charter_status": cls._charter_status(record),
            "created_at": record.created_at.isoformat(),
        }

    @staticmethod
    def _issue(issue: IssueRecord) -> dict[str, Any]:
        return {
            "issue_id": issue.issue_id,
            "status": issue.status.value,
            "severity": issue.severity.value,
            "issue_type": issue.issue_type.value,
            "title": issue.title,
            "affected_task_id": issue.affected_task_id,
            "assigned_role": issue.assigned_role,
            "opened_by_role": issue.opened_by_role,
            "created_at": issue.created_at.isoformat(),
        }


def create_mcp_server(tools: AgentForgeMCPTools) -> FastMCP:
    server = FastMCP(SERVER_NAME)

    @server.tool(name="list_missions", description="List missions, optionally filtered by stage.")
    async def list_missions(
        status_filter: str | None = None,
        limit: Annotated[int, Field(ge=MIN_LIMIT, le=MAX_LIMIT)] = 20,
    ) -> list[dict[str, Any]]:
        return await tools.list_missions(status_filter, limit)

    @server.tool(
        name="start_mission", description="Start a mission from a natural-language objective."
    )
    async def start_mission(
        objective: Annotated[str, Field(min_length=1, max_length=MAX_OBJECTIVE_CHARS)],
        constraints: Annotated[list[str], Field(max_length=MAX_CONSTRAINTS)] | None = None,
    ) -> dict[str, Any]:
        return await tools.start_mission(objective, constraints)

    @server.tool(
        name="get_mission_trace",
        description="Read-only trace: stage, agent passports, issue counts and cost totals.",
    )
    async def get_mission_trace(mission_id: str) -> dict[str, Any]:
        return await tools.get_mission_trace(mission_id)

    @server.tool(name="list_open_issues", description="List unresolved Central Issue Hub issues.")
    async def list_open_issues(
        mission_id: str, mandatory_only: bool = False
    ) -> list[dict[str, Any]]:
        return await tools.list_open_issues(mission_id, mandatory_only)

    return server


async def _serve() -> None:
    settings = get_settings()
    engine = create_db_engine(settings.database_url)
    await init_db(engine)
    factory = create_session_factory(engine)
    configure_session_factory(factory)
    gateway = HttpKiroGatewayClient(
        settings.kiro_gateway_url, settings.kiro_gateway_timeout_seconds
    )
    try:
        launcher = FreshAgentLauncher(gateway, settings.agents_dir)
        await create_mcp_server(AgentForgeMCPTools(factory, launcher, settings)).run_stdio_async()
    finally:
        await gateway.aclose()
        await engine.dispose()


def main() -> None:
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
