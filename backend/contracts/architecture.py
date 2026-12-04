"""Versioned architecture contracts: module boundaries, review verdicts and lock records."""

from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.contracts.mission import NonBlank

_FROZEN = ConfigDict(extra="forbid", frozen=True)


class ArchitectureNotLockedError(Exception):
    """Implementation work was requested while no LOCKED architecture exists."""


class StaleArchitectureVersionError(Exception):
    """A task or worker carries an architecture version that is no longer the active lock."""

    def __init__(self, task_version: int, active_version: int) -> None:
        super().__init__(
            f"task is bound to architecture v{task_version} but v{active_version} is locked"
        )
        self.task_version = task_version
        self.active_version = active_version


class ArchitectureAlreadyLockedError(Exception):
    """An initial architecture was requested for a mission that already has an active lock."""


class ArchitectureModuleSpec(BaseModel):
    model_config = _FROZEN

    name: NonBlank
    responsibility: NonBlank
    owned_paths: list[NonBlank] = Field(min_length=1)
    depends_on: list[str] = Field(default_factory=list)
    public_interfaces: list[str] = Field(default_factory=list)


class ArchitectureContractEdge(BaseModel):
    model_config = _FROZEN

    source_module: NonBlank
    target_module: NonBlank
    contract: NonBlank


class ArchitectureSpec(BaseModel):
    model_config = _FROZEN

    summary: NonBlank
    modules: list[ArchitectureModuleSpec] = Field(min_length=1)
    contract_edges: list[ArchitectureContractEdge] = Field(default_factory=list)
    data_flow: NonBlank
    db_schema: str = ""
    dependencies: list[str] = Field(default_factory=list)
    security_notes: str = ""

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        names = [m.name for m in self.modules]
        if len(set(names)) != len(names):
            raise ValueError("module names must be unique")
        known = set(names)
        for module in self.modules:
            if not set(module.depends_on) <= known:
                raise ValueError(f"module {module.name} depends on an unknown module")
        for edge in self.contract_edges:
            if edge.source_module not in known or edge.target_module not in known:
                raise ValueError("contract edge references an unknown module")
        return self

    def module_names(self) -> list[str]:
        return [m.name for m in self.modules]


class ArchitectureReviewVerdict(BaseModel):
    model_config = _FROZEN

    verdict: Literal["PASS", "FAIL"]
    defects: list[str] = Field(default_factory=list)
    notes: str = ""

    @model_validator(mode="after")
    def _defects_match(self) -> Self:
        if self.verdict == "FAIL" and not self.defects:
            raise ValueError("a FAIL verdict must list its defects")
        if self.verdict == "PASS" and self.defects:
            raise ValueError("a PASS verdict must not list defects")
        return self


class ArchitectureLockRecord(BaseModel):
    model_config = _FROZEN

    lock_id: str
    mission_id: str
    arch_version: int = Field(ge=1)
    status: Literal["DRAFT", "REVIEWED", "LOCKED", "SUPERSEDED"]
    spec: ArchitectureSpec
    reviewer_verdict: ArchitectureReviewVerdict
    locked_at: datetime
