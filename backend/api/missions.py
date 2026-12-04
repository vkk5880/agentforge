"""Mission lifecycle REST endpoints."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agent_runtime import (
    ContextViolationError,
    FreshAgentLauncher,
    HttpKiroGatewayClient,
    KiroGatewayError,
    OutputValidationError,
    SessionIsolationViolationError,
)
from backend.api.common import get_event_session
from backend.config import Settings
from backend.contracts import ClarificationAnswer, MissionCreateRequest, MissionRecordResponse
from backend.contracts.mission import NonBlank
from backend.db import get_session_factory
from backend.mission_engine import (
    InvalidStageTransitionError,
    MissionController,
    MissionNotFoundError,
)
from backend.monitoring.cost_tracker import ModelRateCard
from backend.monitoring.run_recorder import RecordingLauncher, RunRecorder
from backend.settings_engine.provider import RoleDefaults
from backend.settings_engine.reader import DbRoleSettingsReader

router = APIRouter(prefix="/api/v1/missions", tags=["missions"])


class ClarifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    answers: list[ClarificationAnswer]


class ApproveCharterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    approved_by: NonBlank
    version: int | None = None


def get_settings_dep(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_gateway_client(request: Request) -> HttpKiroGatewayClient:
    gateway: HttpKiroGatewayClient = request.app.state.gateway_client
    return gateway


def get_fresh_launcher(
    request: Request,
    gateway: Annotated[HttpKiroGatewayClient, Depends(get_gateway_client)],
    settings: Annotated[Settings, Depends(get_settings_dep)],
    session: Annotated[AsyncSession, Depends(get_event_session)],
) -> RecordingLauncher:
    """The shared launcher, wrapped so every real run is recorded in this request's session.

    One FreshAgentLauncher per gateway keeps retired-session tracking across requests.
    """
    launcher: FreshAgentLauncher | None = getattr(request.app.state, "launcher", None)
    if launcher is None or launcher.gateway is not gateway:
        launcher = FreshAgentLauncher(
            gateway,
            settings.agents_dir,
            settings_reader=DbRoleSettingsReader(
                get_session_factory, RoleDefaults.from_settings(settings)
            ),
        )
        request.app.state.launcher = launcher
    recorder = RunRecorder(
        session,
        ModelRateCard(
            prompt_usd_per_1k=settings.prompt_usd_per_1k,
            completion_usd_per_1k=settings.completion_usd_per_1k,
        ),
        settings.usd_per_credit,
    )
    return RecordingLauncher(launcher, recorder)


def get_mission_controller(
    session: Annotated[AsyncSession, Depends(get_event_session)],
    launcher: Annotated[RecordingLauncher, Depends(get_fresh_launcher)],
    settings: Annotated[Settings, Depends(get_settings_dep)],
) -> MissionController:
    return MissionController(session, launcher, settings.max_clarification_rounds)


Controller = Annotated[MissionController, Depends(get_mission_controller)]


def register_error_handlers(app: FastAPI) -> None:
    def _handler(code: int) -> Any:
        async def handle(_: Request, exc: Exception) -> Any:
            return JSONResponse(status_code=code, content={"detail": str(exc)})

        return handle

    app.add_exception_handler(MissionNotFoundError, _handler(status.HTTP_404_NOT_FOUND))
    app.add_exception_handler(InvalidStageTransitionError, _handler(status.HTTP_409_CONFLICT))
    app.add_exception_handler(ValueError, _handler(status.HTTP_422_UNPROCESSABLE_CONTENT))
    for exc_type in (
        KiroGatewayError,
        OutputValidationError,
        ContextViolationError,
        SessionIsolationViolationError,
    ):
        app.add_exception_handler(exc_type, _handler(status.HTTP_502_BAD_GATEWAY))


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_mission(body: MissionCreateRequest, ctl: Controller) -> MissionRecordResponse:
    return await ctl.create_mission(body)


@router.get("")
async def list_missions(ctl: Controller) -> list[MissionRecordResponse]:
    return await ctl.list_missions()


@router.get("/{mission_id}")
async def get_mission(mission_id: str, ctl: Controller) -> MissionRecordResponse:
    return await ctl.get_mission(mission_id)


@router.post("/{mission_id}/clarify")
async def clarify(mission_id: str, body: ClarifyRequest, ctl: Controller) -> MissionRecordResponse:
    return await ctl.submit_clarification_answer(mission_id, body.answers)


@router.post("/{mission_id}/approve-charter")
async def approve_charter(
    mission_id: str, body: ApproveCharterRequest, ctl: Controller
) -> MissionRecordResponse:
    return await ctl.approve_charter(mission_id, body.approved_by, body.version)
