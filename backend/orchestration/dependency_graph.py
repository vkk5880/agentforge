"""Deterministic task graph engine: topology, tiers, critical path and file-ownership conflicts."""

import heapq
import re
from itertools import combinations
from pathlib import PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.contracts.mission import NonBlank
from backend.contracts.permissions import normalize_branch_path

_TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_GLOB = re.compile(r"[*?\[]")
TaskStatus = Literal[
    "PENDING",
    "SCHEDULED",
    "IN_PROGRESS",
    "COMPLETED",
    "FAILED",
    "INVALIDATED",
    "SUPERSEDED",
    "MERGED",
]


class CyclicDependencyError(Exception):
    """The task graph has a cycle, a self dependency or a dangling dependency id."""


class DuplicateTaskError(ValueError):
    pass


def normalize_owned_path(path: str) -> str:
    """Repo-relative POSIX path without leading or trailing slash; globs reduce to a prefix."""
    cleaned = path.strip().replace("\\", "/")
    parts = [p for p in PurePosixPath(cleaned).parts if p not in {"/", "."}]
    if not parts or ".." in parts:
        raise ValueError(f"unsafe or empty owned path: {path!r}")
    kept: list[str] = []
    for part in parts:
        if _GLOB.search(part):
            break
        kept.append(part)
    if not kept:
        raise ValueError(f"owned path {path!r} has no concrete prefix")
    return "/".join(kept)


def paths_overlap(a: str, b: str) -> bool:
    """True when one normalized path equals or contains the other."""
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def within_any(path: str, prefixes: list[str]) -> bool:
    return any(path == p or path.startswith(p + "/") for p in prefixes)


class ImplementationTaskNode(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str
    group_id: NonBlank
    module: NonBlank
    title: NonBlank
    owned_paths: list[str] = Field(min_length=1)
    read_scopes: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    estimated_minutes: int = Field(ge=1, le=100_000)
    acceptance_criteria: list[NonBlank] = Field(min_length=1)
    arch_version: int = Field(ge=1)
    test_change_issue_id: str | None = None
    status: TaskStatus = "PENDING"

    @field_validator("task_id")
    @classmethod
    def _safe_id(cls, value: str) -> str:
        if not _TASK_ID.fullmatch(value):
            raise ValueError(f"task id must match {_TASK_ID.pattern}")
        return value

    @field_validator("owned_paths")
    @classmethod
    def _owned(cls, value: list[str]) -> list[str]:
        return sorted({normalize_owned_path(v) for v in value})

    @field_validator("read_scopes")
    @classmethod
    def _reads(cls, value: list[str]) -> list[str]:
        return sorted({normalize_branch_path(v) for v in value})

    @field_validator("depends_on")
    @classmethod
    def _deps(cls, value: list[str]) -> list[str]:
        return sorted(set(value))


class CriticalPathMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    topological_order: list[str]
    parallel_tiers: list[list[str]]
    critical_path_task_ids: list[str]
    critical_path_minutes: int
    file_conflict_pairs: list[tuple[str, str]]


class TaskDependencyGraph:
    @staticmethod
    def validate_and_compute_metrics(nodes: list[ImplementationTaskNode]) -> CriticalPathMetrics:
        by_id: dict[str, ImplementationTaskNode] = {}
        for node in nodes:
            if node.task_id in by_id:
                raise DuplicateTaskError(f"duplicate task id {node.task_id!r}")
            by_id[node.task_id] = node
        for node in nodes:
            missing = [d for d in node.depends_on if d not in by_id]
            if missing:
                raise CyclicDependencyError(f"{node.task_id} depends on unknown tasks {missing}")
            if node.task_id in node.depends_on:
                raise CyclicDependencyError(f"{node.task_id} depends on itself")

        order = _kahn(by_id)
        level: dict[str, int] = {}
        dist: dict[str, int] = {}
        best_pred: dict[str, str | None] = {}
        ancestors: dict[str, set[str]] = {}
        for task_id in order:
            node = by_id[task_id]
            deps = node.depends_on
            level[task_id] = 1 + max((level[d] for d in deps), default=-1)
            pred = max(deps, key=lambda d: (dist[d], d), default=None)
            best_pred[task_id] = pred
            dist[task_id] = node.estimated_minutes + (dist[pred] if pred else 0)
            anc: set[str] = set()
            for dep in deps:
                anc |= ancestors[dep] | {dep}
            ancestors[task_id] = anc

        tiers: list[list[str]] = [[] for _ in range(max(level.values(), default=-1) + 1)]
        for task_id in order:
            tiers[level[task_id]].append(task_id)
        tiers = [sorted(t) for t in tiers]

        path: list[str] = []
        total = 0
        if dist:
            end = max(dist, key=lambda t: (dist[t], t))
            total = dist[end]
            cursor: str | None = end
            while cursor is not None:
                path.append(cursor)
                cursor = best_pred[cursor]
            path.reverse()

        conflicts = [
            (a, b)
            for a, b in combinations(sorted(by_id), 2)
            if a not in ancestors[b]
            and b not in ancestors[a]
            and any(
                paths_overlap(pa, pb) for pa in by_id[a].owned_paths for pb in by_id[b].owned_paths
            )
        ]
        return CriticalPathMetrics(
            topological_order=order,
            parallel_tiers=tiers,
            critical_path_task_ids=path,
            critical_path_minutes=total,
            file_conflict_pairs=conflicts,
        )


def _kahn(by_id: dict[str, ImplementationTaskNode]) -> list[str]:
    indegree = {t: len(n.depends_on) for t, n in by_id.items()}
    dependents: dict[str, list[str]] = {t: [] for t in by_id}
    for task_id, node in by_id.items():
        for dep in node.depends_on:
            dependents[dep].append(task_id)
    ready = [t for t, d in indegree.items() if d == 0]
    heapq.heapify(ready)
    order: list[str] = []
    while ready:
        current = heapq.heappop(ready)
        order.append(current)
        for nxt in dependents[current]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(ready, nxt)
    if len(order) != len(by_id):
        stuck = sorted(set(by_id) - set(order))
        raise CyclicDependencyError(f"dependency cycle among tasks {stuck}")
    return order
