"""FastAPI application factory."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from backend.agent_runtime import HttpKiroGatewayClient
from backend.api import (
    graph_router,
    hub_router,
    issues_router,
    missions_router,
    monitoring_router,
    permissions_router,
    settings_router,
    stream_router,
    tasks_router,
)
from backend.api.common import register_governance_error_handlers
from backend.api.missions import register_error_handlers
from backend.api.settings import register_settings_error_handlers
from backend.api.stream import MissionEventBroadcaster
from backend.api.tasks import register_task_error_handlers
from backend.config import Settings, get_settings
from backend.db import (
    configure_session_factory,
    create_db_engine,
    create_session_factory,
    init_db,
)

UI_ORIGINS = ["http://localhost:5173", "http://127.0.0.1:5173"]


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_db_engine(resolved.database_url)
        await init_db(engine)
        configure_session_factory(create_session_factory(engine))
        gateway = HttpKiroGatewayClient.from_settings(resolved)
        app.state.gateway_client = gateway
        try:
            yield
        finally:
            configure_session_factory(None)
            await gateway.aclose()
            await engine.dispose()

    app = FastAPI(title=resolved.app_name, lifespan=lifespan)
    app.state.settings = resolved
    app.state.launcher = None
    app.state.broadcaster = MissionEventBroadcaster()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=UI_ORIGINS,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=[
            "Content-Type",
            "X-Agent-Id",
            "X-Agent-Run-Id",
            "X-Agent-Role",
            "X-Assigned-Branch",
            "X-Task-Id",
            "X-Principal",
            "X-Principal-Id",
            "X-Owner-Token",
        ],
    )
    register_error_handlers(app)
    register_governance_error_handlers(app)
    register_task_error_handlers(app)
    register_settings_error_handlers(app)
    app.include_router(missions_router)
    app.include_router(hub_router)
    app.include_router(issues_router)
    app.include_router(permissions_router)
    app.include_router(tasks_router)
    app.include_router(stream_router)
    app.include_router(monitoring_router)
    app.include_router(graph_router)
    app.include_router(settings_router)

    @app.get("/api/v1/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "milestone": "M1"}

    return app


app = create_app()
