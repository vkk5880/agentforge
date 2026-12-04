"""Typed runtime settings for AgentForge."""

from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[1]
_ASYNC_PREFIXES = ("sqlite+aiosqlite://", "postgresql+asyncpg://")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AGENTFORGE_", extra="ignore")

    app_name: str = "AgentForge"
    app_env: Literal["development", "test", "production"] = "development"
    database_url: str = "sqlite+aiosqlite:///./data/agentforge.db"
    kiro_gateway_url: str = "http://localhost:8787"
    kiro_gateway_timeout_seconds: float = Field(default=120.0, gt=0)
    agents_dir: Path = PROJECT_ROOT / "agents"
    data_dir: Path = PROJECT_ROOT / "data"
    repo_root: Path = PROJECT_ROOT
    worktree_root: Path = PROJECT_ROOT / "data" / "worktrees"
    candidate_worktree: Path | None = None
    max_clarification_rounds: int = Field(default=3, ge=1)
    sse_heartbeat_seconds: float = Field(default=15.0, gt=0)
    budget_ceiling_usd: Decimal = Field(default=Decimal("25.00"), ge=0)
    prompt_usd_per_1k: Decimal = Field(default=Decimal("0.003"), ge=0)
    completion_usd_per_1k: Decimal = Field(default=Decimal("0.015"), ge=0)
    replay_fixture_path: Path | None = None

    @field_validator("database_url")
    @classmethod
    def _require_async_driver(cls, value: str) -> str:
        if not value.startswith(_ASYNC_PREFIXES):
            raise ValueError(
                "database_url must use an async driver: sqlite+aiosqlite:// or postgresql+asyncpg://"
            )
        return value

    @field_validator("agents_dir", "data_dir", "repo_root", "worktree_root")
    @classmethod
    def _resolve_path(cls, value: Path) -> Path:
        return value if value.is_absolute() else (PROJECT_ROOT / value).resolve()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
