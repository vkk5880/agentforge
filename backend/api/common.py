"""Shared caller identity, capability enforcement and governance error mapping."""

import hmac
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Header, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts.graph import hub_access_edge
from backend.contracts.permissions import (
    AccessAction,
    AccessCheckDecision,
    AccessCheckRequest,
    AgentRole,
    HubZone,
)
from backend.db import get_db_session
from backend.db.models import MissionRow
from backend.issue_hub import (
    IllegalIssueTransitionError,
    IssueAuthorityError,
    IssueNotFoundError,
    SelfResolutionForbiddenError,
    StageGateBlockedError,
)
from backend.knowledge_hub import (
    CapabilityACLEngine,
    PermissionDeniedError,
    RequestAlreadyClaimedError,
    RequestNotFoundError,
    RequestOwnershipError,
)
from backend.knowledge_hub.access_audit import record_access
from backend.mission_engine import MissionNotFoundError
from backend.monitoring.events import publish_session_event
from backend.permissions import SensitivePolicyViolationError
from backend.permissions.human_resolution import (
    DecisionAlreadyResolvedError,
    DecisionNotFoundError,
    DecisionNotPendingError,
)


async def get_event_session(
    request: Request, session: Annotated[AsyncSession, Depends(get_db_session)]
) -> AsyncSession:
    """The request session, tagged with the broadcaster so services can publish graph events."""
    session.info["broadcaster"] = request.app.state.broadcaster
    return session


Session = Annotated[AsyncSession, Depends(get_event_session)]


class AgentIdentity(BaseModel):
    model_config = ConfigDict(frozen=True)

    agent_id: str
    run_id: str
    role: AgentRole
    assigned_branch: str | None = None
    task_id: str | None = None


def get_identity(
    x_agent_id: Annotated[str, Header(min_length=1)],
    x_agent_run_id: Annotated[str, Header(min_length=1)],
    x_agent_role: Annotated[AgentRole, Header()],
    x_assigned_branch: Annotated[str | None, Header()] = None,
    x_task_id: Annotated[str | None, Header()] = None,
) -> AgentIdentity:
    return AgentIdentity(
        agent_id=x_agent_id,
        run_id=x_agent_run_id,
        role=x_agent_role,
        assigned_branch=x_assigned_branch,
        task_id=x_task_id,
    )


Identity = Annotated[AgentIdentity, Depends(get_identity)]

HUMAN_OWNER = "human-owner"


class PrincipalForbiddenError(Exception):
    """The caller is not the Master or the human owner."""


class Principal(BaseModel):
    """The only callers allowed to change settings, ACL grants and permission decisions."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["master", "human-owner"]
    actor: str


class OwnerTokenNotConfiguredError(Exception):
    """AGENTFORGE_OWNER_TOKEN is unset, so the protected routes refuse every caller."""


class OwnerTokenInvalidError(Exception):
    """The X-Owner-Token header is missing or wrong."""


def require_owner_token(
    request: Request, x_owner_token: Annotated[str | None, Header(max_length=512)] = None
) -> None:
    """Fail closed: refuse unless the caller presents the backend's owner token."""
    configured = request.app.state.settings.owner_token
    expected = configured.get_secret_value() if configured is not None else ""
    if not expected:
        raise OwnerTokenNotConfiguredError(
            "AGENTFORGE_OWNER_TOKEN is not set; this endpoint is disabled"
        )
    if x_owner_token is None or not hmac.compare_digest(
        x_owner_token.encode("utf-8"), expected.encode("utf-8")
    ):
        raise OwnerTokenInvalidError("a valid X-Owner-Token header is required")


OwnerToken = Depends(require_owner_token)


def get_principal(
    _: Annotated[None, OwnerToken],
    x_principal: Annotated[str | None, Header()] = None,
    x_principal_id: Annotated[str | None, Header(max_length=128)] = None,
    x_agent_role: Annotated[str | None, Header()] = None,
    x_agent_id: Annotated[str | None, Header(max_length=128)] = None,
) -> Principal:
    """Resolve the caller. The owner token proves the caller holds the backend credential.

    Defined once; every state-changing settings route depends on it. The headers then only
    choose between the Master and the human owner, and agents without the token get nothing.
    """
    if x_agent_role is not None:
        if x_agent_role != AgentRole.MASTER.value or not x_agent_id:
            raise PrincipalForbiddenError(
                f"role {x_agent_role} may not change settings; only the Master or the human owner"
            )
        return Principal(kind="master", actor=x_agent_id)
    if x_principal == HUMAN_OWNER:
        return Principal(kind="human-owner", actor=(x_principal_id or HUMAN_OWNER).strip())
    raise PrincipalForbiddenError("only the Master or the human owner may change settings")


PrincipalDep = Annotated[Principal, Depends(get_principal)]


async def require_mission(mission_id: str, session: Session) -> str:
    found = await session.scalar(
        select(MissionRow.mission_id).where(MissionRow.mission_id == mission_id)
    )
    if found is None:
        raise MissionNotFoundError(mission_id)
    return mission_id


MissionId = Annotated[str, Depends(require_mission)]


def require_role(identity: AgentIdentity, *roles: AgentRole) -> None:
    if identity.role not in roles:
        allowed = ", ".join(r.value for r in roles)
        raise PermissionDeniedError(
            AccessCheckDecision(
                allowed=False,
                matched_rule="role_required",
                denial_reason=(
                    f"{identity.role.value} may not perform this action; requires {allowed}"
                ),
            )
        )


async def enforce_hub_access(
    session: AsyncSession,
    mission_id: str,
    identity: AgentIdentity,
    action: AccessAction,
    zone: HubZone,
    branch_path: str,
) -> None:
    req = AccessCheckRequest(
        mission_id=mission_id,
        agent_id=identity.agent_id,
        agent_run_id=identity.run_id,
        role=identity.role,
        action=action,
        zone=zone,
        branch_path=branch_path,
        assigned_branch=identity.assigned_branch,
        task_id=identity.task_id,
    )
    decision = await CapabilityACLEngine(session).check_access(req)
    row = await record_access(session, req, decision)
    edge = hub_access_edge(
        identity.run_id, action.value, zone.value, row.path, decision.allowed, 1, row.created_at
    )
    if not decision.allowed:
        await session.commit()  # keep the audit row of the refused attempt
    await publish_session_event(
        session, mission_id, "graph.edge_added", edge.model_dump(mode="json")
    )
    if not decision.allowed:
        raise PermissionDeniedError(decision)


def register_governance_error_handlers(app: FastAPI) -> None:
    def _handler(code: int, label: str) -> Any:
        async def handle(_: Request, exc: Exception) -> Any:
            return JSONResponse(status_code=code, content={"detail": str(exc), "code": label})

        return handle

    async def gate_blocked(_: Request, exc: Exception) -> Any:
        assert isinstance(exc, StageGateBlockedError)
        ev = exc.evaluation
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "detail": ev.summary,
                "code": "STAGE_GATE_BLOCKED",
                "blocking_issue_ids": ev.blocking_issue_ids,
                "unverified_fixed_ids": ev.unverified_fixed_ids,
                "undecided_optional_ids": ev.undecided_optional_ids,
                "requires_user_approval_ids": ev.requires_user_approval_ids,
            },
        )

    forbidden = status.HTTP_403_FORBIDDEN
    conflict = status.HTTP_409_CONFLICT
    not_found = status.HTTP_404_NOT_FOUND
    app.add_exception_handler(PermissionDeniedError, _handler(forbidden, "PERMISSION_DENIED"))
    app.add_exception_handler(DecisionNotFoundError, _handler(not_found, "DECISION_NOT_FOUND"))
    app.add_exception_handler(
        DecisionAlreadyResolvedError, _handler(conflict, "PERMISSION_ALREADY_RESOLVED")
    )
    app.add_exception_handler(DecisionNotPendingError, _handler(conflict, "PERMISSION_NOT_PENDING"))
    app.add_exception_handler(PrincipalForbiddenError, _handler(forbidden, "PRINCIPAL_FORBIDDEN"))
    app.add_exception_handler(OwnerTokenInvalidError, _handler(forbidden, "OWNER_TOKEN_INVALID"))
    app.add_exception_handler(
        OwnerTokenNotConfiguredError,
        _handler(status.HTTP_503_SERVICE_UNAVAILABLE, "OWNER_TOKEN_NOT_CONFIGURED"),
    )
    app.add_exception_handler(
        SensitivePolicyViolationError, _handler(forbidden, "SENSITIVE_POLICY_VIOLATION")
    )
    app.add_exception_handler(IssueAuthorityError, _handler(forbidden, "MASTER_REQUIRED"))
    app.add_exception_handler(RequestOwnershipError, _handler(forbidden, "NOT_REQUEST_OWNER"))
    app.add_exception_handler(
        RequestAlreadyClaimedError, _handler(conflict, "REQUEST_ALREADY_CLAIMED")
    )
    app.add_exception_handler(
        IllegalIssueTransitionError, _handler(conflict, "ILLEGAL_ISSUE_TRANSITION")
    )
    app.add_exception_handler(
        SelfResolutionForbiddenError, _handler(conflict, "SELF_RESOLUTION_FORBIDDEN")
    )
    app.add_exception_handler(StageGateBlockedError, gate_blocked)
    app.add_exception_handler(IssueNotFoundError, _handler(not_found, "ISSUE_NOT_FOUND"))
    app.add_exception_handler(RequestNotFoundError, _handler(not_found, "REQUEST_NOT_FOUND"))
