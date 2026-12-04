import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from backend.config import Settings, get_settings

ROOT = Path(__file__).resolve().parents[2]


def test_defaults() -> None:
    get_settings.cache_clear()
    s = get_settings()
    assert "aiosqlite" in s.database_url
    assert s.kiro_gateway_timeout_seconds > 0
    assert s.max_clarification_rounds >= 1
    assert s.agents_dir.is_absolute()
    assert s.data_dir.is_absolute()
    assert get_settings() is s


@pytest.mark.parametrize("url", ["sqlite:///bad.db", "postgresql://bad"])
def test_sync_dsn_rejected(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFORGE_DATABASE_URL", url)
    get_settings.cache_clear()
    with pytest.raises(ValidationError):
        Settings()
    get_settings.cache_clear()


def test_postgres_async_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "AGENTFORGE_DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/kc"
    )
    get_settings.cache_clear()
    assert get_settings().database_url.startswith("postgresql+asyncpg://")
    get_settings.cache_clear()


def test_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFORGE_MAX_CLARIFICATION_ROUNDS", "0")
    with pytest.raises(ValidationError):
        Settings()
    monkeypatch.delenv("AGENTFORGE_MAX_CLARIFICATION_ROUNDS")
    monkeypatch.setenv("AGENTFORGE_KIRO_GATEWAY_TIMEOUT_SECONDS", "0")
    with pytest.raises(ValidationError):
        Settings()


def test_manifest_keys() -> None:
    data = json.loads((ROOT / "app.json").read_text())
    for key in ("name", "version", "displayName", "description", "license", "agents", "backend"):
        assert key in data
    assert data["name"] == "agentforge"


def test_all_dependencies_pinned() -> None:
    for line in (ROOT / "requirements.txt").read_text().splitlines():
        if line.strip():
            assert re.fullmatch(r"[A-Za-z0-9_.\-]+==[0-9][^=<>~^,\s]*", line.strip()), line
    pyproject = (ROOT / "pyproject.toml").read_text()
    for spec in re.findall(r'^\s*"([A-Za-z0-9_.\-]+[^"]*)",?$', pyproject, re.M):
        if re.match(r"[A-Za-z]", spec) and "=" in spec:
            assert "==" in spec and not re.search(r"[<>~^]", spec), spec
