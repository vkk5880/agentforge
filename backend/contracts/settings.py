"""Strict contracts for per-role runtime settings, the live model list and ACL grants."""

import re
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    field_validator,
)

from backend.contracts.permissions import AgentRole, HubZone, normalize_branch_path

_STRICT = ConfigDict(extra="forbid", strict=True)
_FROZEN = ConfigDict(extra="forbid", frozen=True)

MIN_BUDGET_USD = Decimal("0.01")
MAX_BUDGET_USD = Decimal("100000")
MIN_TIMEOUT_SECONDS = 5
MAX_TIMEOUT_SECONDS = 3600
MIN_RETRIES = 1
MAX_RETRIES = 10
MIN_CHALLENGE_ROUNDS = 1
MAX_CHALLENGE_ROUNDS = 10
_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$")
_MAX_USD_PLACES = 6

Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class RoleSettingsUpdate(BaseModel):
    """Full replacement of one role's limits. `expected_version` is the optimistic lock."""

    model_config = _STRICT

    expected_version: int = Field(ge=0)
    budget_ceiling_usd: Decimal = Field(strict=False)
    timeout_seconds: int = Field(ge=MIN_TIMEOUT_SECONDS, le=MAX_TIMEOUT_SECONDS)
    max_retries: int = Field(ge=MIN_RETRIES, le=MAX_RETRIES)
    max_challenge_rounds: int = Field(ge=MIN_CHALLENGE_ROUNDS, le=MAX_CHALLENGE_ROUNDS)
    model: str | None = None
    reason: Reason

    @field_validator("budget_ceiling_usd")
    @classmethod
    def _budget(cls, value: Decimal) -> Decimal:
        if not value.is_finite():
            raise ValueError("budget_ceiling_usd must be finite")
        exponent = value.as_tuple().exponent
        if not isinstance(exponent, int) or -exponent > _MAX_USD_PLACES:
            raise ValueError(f"budget_ceiling_usd allows at most {_MAX_USD_PLACES} decimal places")
        if not MIN_BUDGET_USD <= value <= MAX_BUDGET_USD:
            raise ValueError(
                f"budget_ceiling_usd must be between {MIN_BUDGET_USD} and {MAX_BUDGET_USD}"
            )
        return value

    @field_validator("model")
    @classmethod
    def _model(cls, value: str | None) -> str | None:
        if value is not None and not _MODEL_ID.fullmatch(value):
            raise ValueError("model is not a valid model id")
        return value


class EffectiveRoleSettings(BaseModel):
    """What the launcher and the orchestration loops actually use for one role."""

    model_config = _FROZEN

    role: str
    budget_ceiling_usd: Decimal
    timeout_seconds: float = Field(gt=0)
    max_retries: int = Field(ge=1)
    max_challenge_rounds: int = Field(ge=1)
    model: str | None
    version: int = Field(ge=0)
    source: Literal["default", "override"]


class RoleSettingsView(EffectiveRoleSettings):
    # False means no loop reads that limit for this role; the value is shown but not editable.
    max_retries_editable: bool = True
    max_challenge_rounds_editable: bool = True
    updated_by: str | None = None
    updated_at: datetime | None = None
    reason: str | None = None


class RoleSettingsVersion(BaseModel):
    model_config = _FROZEN

    role: str
    version: int
    budget_ceiling_usd: Decimal
    timeout_seconds: int
    max_retries: int
    max_challenge_rounds: int
    model: str | None
    author: str
    reason: str
    created_at: datetime


class GatewayModel(BaseModel):
    model_config = _FROZEN

    name: str
    description: str = ""


class ModelsResponse(BaseModel):
    model_config = _FROZEN

    models: list[GatewayModel]


class AgentCatalogResponse(BaseModel):
    model_config = _FROZEN

    catalog: JsonValue


GrantMode = Literal["read", "write"]


class AclGrantCreate(BaseModel):
    """A durable role-level hub grant, limited to the branch-addressed zones."""

    model_config = ConfigDict(extra="forbid")

    role: AgentRole
    zone: HubZone
    path: str = Field(min_length=1, max_length=512)
    mode: GrantMode
    reason: Reason

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        return normalize_branch_path(value)


class AclGrantView(BaseModel):
    model_config = _FROZEN

    id: int
    role: AgentRole
    zone: HubZone
    path: str
    mode: GrantMode
    reason: str
    granted_by: str
    created_at: datetime
    revoked: bool
    revoked_by: str | None = None
    revoked_at: datetime | None = None


class SettingsAuditEntry(BaseModel):
    model_config = _FROZEN

    id: int
    action: str
    actor: str
    actor_kind: str
    subject: str
    detail: dict[str, JsonValue]
    created_at: datetime
