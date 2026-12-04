"""Test-only seeding helpers for research-engine tests."""

import json
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts import MissionCharter, MissionStage
from backend.knowledge_hub import HubArtifactWrite, KnowledgeHubRepository


def make_charter(mission_id: str) -> MissionCharter:
    return MissionCharter(
        mission_id=mission_id,
        version=2,
        title="Shop",
        raw_request="Build an e-commerce platform",
        objective="Deliver an e-commerce platform",
        requirements=["Catalog", "Checkout", "Payments"],
        constraints=["Use Python", "EU only"],
        acceptance_criteria=["Checkout completes", "Payments are reconciled"],
        stage=MissionStage.BROAD_RESEARCH,
        approved_at=datetime(2026, 1, 1, tzinfo=UTC),
        approved_by="user",
    )


async def seed_charter(session: AsyncSession, mission_id: str) -> MissionCharter:
    charter = make_charter(mission_id)
    await KnowledgeHubRepository(session).write_artifact(
        mission_id,
        "MISSION_CHARTER",
        "charter",
        HubArtifactWrite(content=json.dumps(charter.model_dump(mode="json"))),
        "master-seed",
        "MASTER",
    )
    return charter
