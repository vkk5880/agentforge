"""SHA-256 immutability guard for the protected tests/baseline suite."""

import hashlib
import os
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts.permissions import AgentRole, HubZone
from backend.issue_hub import IssueHubRepository, is_approved_test_change
from backend.knowledge_hub import KnowledgeHubRepository
from backend.research_engine._common import scoped_access, write_json

BASELINE_DIR = "tests/baseline"
MANIFEST_PATH = "verification/baseline_manifest.json"
_IGNORED_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
_IGNORED_SUFFIXES = (".pyc", ".pyo")


class BaselineTamperError(Exception):
    def __init__(self, modified: list[str], deleted: list[str]) -> None:
        super().__init__(
            f"protected baseline changed without an approved TEST_CHANGE issue: "
            f"modified={modified[:5]} deleted={deleted[:5]}"
        )
        self.modified_files = modified
        self.deleted_files = deleted


class BaselineManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    root_hash: str
    file_hashes: dict[str, str]
    captured_at: datetime


class BaselineIntegrityResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    intact: bool
    modified_files: list[str]
    deleted_files: list[str]
    authorized_by_issue_id: str | None = None


def _file_digest(path: Path) -> str:
    if path.is_symlink():
        return hashlib.sha256(b"symlink:" + os.readlink(path).encode()).hexdigest()
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _hash_tree(repo_root: Path) -> dict[str, str]:
    base = repo_root / BASELINE_DIR
    hashes: dict[str, str] = {}
    if not base.is_dir():
        return hashes
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIRS)
        for name in sorted(filenames):
            if name.endswith(_IGNORED_SUFFIXES):
                continue
            full = Path(dirpath) / name
            hashes[full.relative_to(repo_root).as_posix()] = _file_digest(full)
    return dict(sorted(hashes.items()))


def _root_hash(hashes: dict[str, str]) -> str:
    digest = hashlib.sha256()
    for path, file_hash in sorted(hashes.items()):
        digest.update(f"{path}\0{file_hash}\n".encode())
    return digest.hexdigest()


class BaselineRegressionGuard:
    def __init__(self, issues: IssueHubRepository | None = None) -> None:
        self._issues = issues

    def snapshot_baseline(self, repo_root: str) -> BaselineManifest:
        hashes = _hash_tree(Path(repo_root))
        return BaselineManifest(
            root_hash=_root_hash(hashes), file_hashes=hashes, captured_at=datetime.now(UTC)
        )

    async def verify_integrity(
        self,
        repo_root: str,
        manifest: BaselineManifest,
        approved_test_change_issue_id: str | None = None,
        mission_id: str | None = None,
    ) -> BaselineIntegrityResult:
        current = _hash_tree(Path(repo_root))
        modified = sorted(p for p, h in current.items() if manifest.file_hashes.get(p) != h)
        deleted = sorted(p for p in manifest.file_hashes if p not in current)
        if not modified and not deleted:
            return BaselineIntegrityResult(intact=True, modified_files=[], deleted_files=[])
        authorized = (
            approved_test_change_issue_id is not None
            and mission_id is not None
            and self._issues is not None
            and await is_approved_test_change(
                self._issues, mission_id, approved_test_change_issue_id
            )
        )
        if not authorized:
            raise BaselineTamperError(modified, deleted)
        return BaselineIntegrityResult(
            intact=True,
            modified_files=modified,
            deleted_files=deleted,
            authorized_by_issue_id=approved_test_change_issue_id,
        )


class BaselineManifestStore:
    """Keeps the trusted manifest in the Knowledge Hub so later runs compare against it."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def load(self, mission_id: str) -> BaselineManifest | None:
        record = await KnowledgeHubRepository(self._session).read_artifact(
            mission_id, HubZone.ACCESS_CONTROL_DECISIONS.value, MANIFEST_PATH
        )
        return BaselineManifest.model_validate_json(record.content) if record else None

    async def save(self, mission_id: str, manifest: BaselineManifest) -> None:
        async with scoped_access(
            self._session,
            mission_id,
            role=AgentRole.MASTER,
            name="baseline-guard",
            task_id=f"baseline-manifest-{mission_id}",
        ) as access:
            await write_json(
                self._session,
                access,
                HubZone.ACCESS_CONTROL_DECISIONS,
                MANIFEST_PATH,
                manifest,
                "Protected baseline manifest",
            )

    async def ensure(self, mission_id: str, repo_root: str) -> BaselineManifest:
        existing = await self.load(mission_id)
        if existing is not None:
            return existing
        manifest = BaselineRegressionGuard().snapshot_baseline(repo_root)
        await self.save(mission_id, manifest)
        return manifest
