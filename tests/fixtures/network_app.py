"""Test-only app harness: the real FastAPI app and launcher over the Kiro Crew gateway emulation."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from pydantic import SecretStr

from backend.agent_runtime import HttpKiroGatewayClient, KiroSpawnRequest
from backend.api.missions import get_gateway_client
from backend.config import Settings
from backend.main import create_app
from tests.fixtures.fake_kiro_crew import FakeKiroCrew

AGENTS = Path(__file__).resolve().parents[2] / "agents"
ORIGIN = "http://gw:5476"
OWNER_TOKEN = "test-owner-token-0123456789"
OWNER = {"X-Owner-Token": OWNER_TOKEN}
HUMAN = {"X-Principal": "human-owner", "X-Principal-Id": "alice"}
MASTER = {"X-Agent-Id": "master", "X-Agent-Run-Id": "RUN-M", "X-Agent-Role": "MASTER"}
GUARDIAN = {"X-Agent-Id": "guardian", "X-Agent-Run-Id": "RUN-G", "X-Agent-Role": "MISSION_GUARDIAN"}
WORKER = {
    "X-Agent-Id": "impl-1",
    "X-Agent-Run-Id": "RUN-W",
    "X-Agent-Role": "IMPLEMENTATION_WORKER",
}

CHARTER = {
    "objective": "Deliver the requested system",
    "requirements": ["Catalog", "Checkout"],
    "constraints": ["Use Python"],
    "acceptance_criteria": ["Checkout completes"],
    "assumptions": ["Single currency"],
}


def default_responder(request: KiroSpawnRequest) -> dict[str, Any]:
    if request.role == "clarifier":
        return {
            "summary": "clear",
            "structured_output": {"questions": [], "ready_for_charter": True},
        }
    if request.role == "permission-agent":
        return {
            "summary": "reviewed",
            "structured_output": {
                "outcome": "APPROVE",
                "rationale": "needed for the task",
                "alternative_summary_path": None,
                "approved_read_prefixes": ["Research/Inventory"],
                "approved_write_prefixes": [],
            },
        }
    return {"summary": "done", "structured_output": CHARTER}


@dataclass
class NetworkHarness:
    app: FastAPI
    client: httpx.AsyncClient
    fake: FakeKiroCrew
    gateway: HttpKiroGatewayClient


@asynccontextmanager
async def network_app(
    tmp_path: Path, responder: Any = default_responder, **overrides: Any
) -> AsyncIterator[NetworkHarness]:
    fake = FakeKiroCrew(responder)
    gateway = HttpKiroGatewayClient(
        ORIGIN,
        5.0,
        transport=httpx.ASGITransport(app=fake.app),
        app_name="agentforge",
        proxy_secret="test-secret",
    )
    values: dict[str, Any] = {
        "database_url": f"sqlite+aiosqlite:///{tmp_path / 'net.db'}",
        "agents_dir": AGENTS,
        "kiro_gateway_timeout_seconds": 5.0,
        "owner_token": SecretStr(OWNER_TOKEN),
        "usd_per_credit": Decimal("0.04"),
        **overrides,
    }
    settings = Settings(**values)
    app = create_app(settings)
    app.dependency_overrides[get_gateway_client] = lambda: gateway
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", headers=OWNER
        ) as client:
            yield NetworkHarness(app, client, fake, gateway)
    await gateway.aclose()
