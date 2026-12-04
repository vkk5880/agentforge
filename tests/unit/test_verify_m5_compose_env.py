import importlib.util
import os
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("verify_m5", ROOT / "scripts" / "verify_m5.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_throwaway_token_supplied_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFORGE_OWNER_TOKEN", raising=False)
    module = _load()
    env = module._compose_validation_env()
    assert len(env["AGENTFORGE_OWNER_TOKEN"]) == 64
    other = module._compose_validation_env()
    assert env["AGENTFORGE_OWNER_TOKEN"] != other["AGENTFORGE_OWNER_TOKEN"]
    assert "AGENTFORGE_OWNER_TOKEN" not in os.environ


def test_empty_token_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFORGE_OWNER_TOKEN", "")
    assert _load()._compose_validation_env()["AGENTFORGE_OWNER_TOKEN"]


def test_existing_token_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFORGE_OWNER_TOKEN", "real-token")
    assert _load()._compose_validation_env()["AGENTFORGE_OWNER_TOKEN"] == "real-token"
