"""Role settings, the live model list and (see acl section) role-level hub grants."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Query, Request, status
from fastapi.responses import JSONResponse

from backend.agent_runtime import GatewayUnavailableError, HttpKiroGatewayClient
from backend.api.common import OwnerToken, PrincipalDep, Session
from backend.api.missions import get_gateway_client, get_settings_dep
from backend.api.stream import Broadcaster
from backend.config import Settings
from backend.contracts.settings import (
    AclGrantCreate,
    AclGrantView,
    AgentCatalogResponse,
    ModelsResponse,
    RoleSettingsUpdate,
    RoleSettingsVersion,
    RoleSettingsView,
    SettingsAuditEntry,
)
from backend.settings_engine.acl import (
    AclGrantInvalidError,
    AclGrantService,
    GrantConflictError,
    GrantNotFoundError,
    GuardianReadOnlyError,
)
from backend.settings_engine.audit import list_audit
from backend.settings_engine.provider import RoleBudgetExceededError, RoleDefaults
from backend.settings_engine.service import (
    InvalidModelError,
    RoleSettingsService,
    SettingNotConsumedError,
    SettingsVersionConflictError,
    UnknownRoleError,
)

# every settings route, read or write, needs the owner token (reads expose audit and grants)
router = APIRouter(prefix="/api/v1/settings", tags=["settings"], dependencies=[OwnerToken])

Gateway = Annotated[HttpKiroGatewayClient, Depends(get_gateway_client)]
AppSettings = Annotated[Settings, Depends(get_settings_dep)]


def get_role_settings_service(
    session: Session, gateway: Gateway, settings: AppSettings
) -> RoleSettingsService:
    return RoleSettingsService(session, RoleDefaults.from_settings(settings), gateway)


RoleSettings = Annotated[RoleSettingsService, Depends(get_role_settings_service)]


def register_settings_error_handlers(app: FastAPI) -> None:
    def _json(code: int, label: str, exc: Exception, **extra: Any) -> JSONResponse:
        return JSONResponse(status_code=code, content={"detail": str(exc), "code": label, **extra})

    async def unknown_role(_: Request, exc: Exception) -> JSONResponse:
        return _json(status.HTTP_404_NOT_FOUND, "ROLE_NOT_FOUND", exc)

    async def conflict(_: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, SettingsVersionConflictError)
        return _json(
            status.HTTP_409_CONFLICT,
            "SETTINGS_VERSION_CONFLICT",
            exc,
            current_version=exc.current,
            expected_version=exc.expected,
        )

    async def invalid_model(_: Request, exc: Exception) -> JSONResponse:
        return _json(status.HTTP_422_UNPROCESSABLE_CONTENT, "INVALID_MODEL", exc)

    async def not_consumed(_: Request, exc: Exception) -> JSONResponse:
        return _json(status.HTTP_422_UNPROCESSABLE_CONTENT, "SETTING_NOT_CONSUMED", exc)

    async def unavailable(_: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, GatewayUnavailableError)
        return _json(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "GATEWAY_UNAVAILABLE",
            exc,
            gateway_code=exc.code,
        )

    async def role_budget(_: Request, exc: Exception) -> JSONResponse:
        return _json(status.HTTP_409_CONFLICT, "ROLE_BUDGET_EXCEEDED", exc)

    async def guardian_read_only(_: Request, exc: Exception) -> JSONResponse:
        return _json(status.HTTP_403_FORBIDDEN, "GUARDIAN_READ_ONLY", exc)

    async def grant_invalid(_: Request, exc: Exception) -> JSONResponse:
        return _json(status.HTTP_422_UNPROCESSABLE_CONTENT, "ACL_GRANT_INVALID", exc)

    async def grant_missing(_: Request, exc: Exception) -> JSONResponse:
        return _json(status.HTTP_404_NOT_FOUND, "GRANT_NOT_FOUND", exc)

    async def grant_conflict(_: Request, exc: Exception) -> JSONResponse:
        return _json(status.HTTP_409_CONFLICT, "GRANT_CONFLICT", exc)

    app.add_exception_handler(GuardianReadOnlyError, guardian_read_only)
    app.add_exception_handler(AclGrantInvalidError, grant_invalid)
    app.add_exception_handler(GrantNotFoundError, grant_missing)
    app.add_exception_handler(GrantConflictError, grant_conflict)
    app.add_exception_handler(UnknownRoleError, unknown_role)
    app.add_exception_handler(SettingsVersionConflictError, conflict)
    app.add_exception_handler(InvalidModelError, invalid_model)
    app.add_exception_handler(SettingNotConsumedError, not_consumed)
    app.add_exception_handler(GatewayUnavailableError, unavailable)
    app.add_exception_handler(RoleBudgetExceededError, role_budget)


@router.get("/roles")
async def list_roles(service: RoleSettings) -> list[RoleSettingsView]:
    return await service.list_roles()


@router.get("/roles/{role}")
async def get_role(role: str, service: RoleSettings) -> RoleSettingsView:
    return await service.get_role(role)


@router.get("/roles/{role}/history")
async def role_history(role: str, service: RoleSettings) -> list[RoleSettingsVersion]:
    return await service.history(role)


@router.put("/roles/{role}")
async def put_role(
    role: str,
    body: RoleSettingsUpdate,
    principal: PrincipalDep,
    session: Session,
    service: RoleSettings,
    broadcaster: Broadcaster,
) -> RoleSettingsView:
    view, changes = await service.update_role(role, body, principal.actor, principal.kind)
    await session.commit()
    await broadcaster.publish_to_active_missions(
        "graph.setting_changed",
        {
            "scope": "role_settings",
            "role": role,
            "version": view.version,
            "changed_fields": sorted(changes),
            "actor": principal.actor,
        },
    )
    return view


@router.get("/models")
async def list_models(gateway: Gateway) -> ModelsResponse:
    return ModelsResponse(models=await gateway.list_models())


@router.get("/agents/catalog")
async def agent_catalog(gateway: Gateway) -> AgentCatalogResponse:
    return AgentCatalogResponse(catalog=await gateway.agent_catalog())


@router.get("/audit")
async def settings_audit(
    session: Session,
    action: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> list[SettingsAuditEntry]:
    return await list_audit(session, action, limit)


@router.get("/acl/grants")
async def list_grants(session: Session, include_revoked: bool = False) -> list[AclGrantView]:
    return await AclGrantService(session).list_grants(include_revoked)


@router.post("/acl/grants", status_code=status.HTTP_201_CREATED)
async def create_grant(
    body: AclGrantCreate, principal: PrincipalDep, session: Session, broadcaster: Broadcaster
) -> AclGrantView:
    view = await AclGrantService(session).grant(body, principal.actor, principal.kind)
    await session.commit()
    await broadcaster.publish_to_active_missions(
        "graph.setting_changed",
        {
            "scope": "acl_grant",
            "change": "granted",
            "grant_id": view.id,
            "role": view.role.value,
            "zone": view.zone.value,
            "path": view.path,
            "mode": view.mode,
            "actor": principal.actor,
        },
    )
    return view


@router.delete("/acl/grants/{grant_id}")
async def revoke_grant(
    grant_id: int, principal: PrincipalDep, session: Session, broadcaster: Broadcaster
) -> AclGrantView:
    view = await AclGrantService(session).revoke(grant_id, principal.actor, principal.kind)
    await session.commit()
    await broadcaster.publish_to_active_missions(
        "graph.setting_changed",
        {
            "scope": "acl_grant",
            "change": "revoked",
            "grant_id": view.id,
            "role": view.role.value,
            "zone": view.zone.value,
            "path": view.path,
            "mode": view.mode,
            "actor": principal.actor,
        },
    )
    return view
