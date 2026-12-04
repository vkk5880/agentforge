"""app.json and agents/*.json follow the real Kiro Crew manifest and agent formats."""

import json
import re
from pathlib import Path

import pytest

from backend.agent_runtime.role_policy import ROLES
from backend.serve import HOST, resolve_port

ROOT = Path(__file__).resolve().parents[2]
APP = json.loads((ROOT / "app.json").read_text(encoding="utf-8"))


def test_manifest_required_fields_and_shape() -> None:
    assert re.fullmatch(r"[a-z][a-z0-9-]*", APP["name"])
    for key in ("version", "displayName", "description"):
        assert isinstance(APP[key], str) and APP[key]
    backend = APP["backend"]
    assert backend["entryPoint"] == "backend.serve"
    assert backend["port"] == "auto"
    assert backend["healthCheck"] == "/api/v1/health"
    assert APP["permissions"]["spawn"] is True
    assert {"/api/spawn", "/api/models", "/api/agents/catalog"} <= set(APP["permissions"]["api"])
    for page in APP["ui"]["pages"]:
        assert {"route", "label", "icon"} <= set(page)


def test_every_listed_agent_exists_with_the_real_format() -> None:
    listed = APP["agents"]
    assert len(listed) == len(set(listed)) == len(ROLES) == 22
    for entry in listed:
        path = ROOT / entry
        assert path.is_file(), entry
        data = json.loads(path.read_text(encoding="utf-8"))
        assert set(data) == {"name", "model", "description", "prompt", "tools"}
        assert data["name"] == path.stem and data["name"] in ROLES
        assert data["model"] == "auto"
        assert data["description"].strip() and data["prompt"].strip()
        assert data["tools"] == []


def test_no_agent_file_is_unlisted() -> None:
    on_disk = sorted(f"agents/{p.name}" for p in (ROOT / "agents").glob("*.json"))
    assert on_disk == sorted(APP["agents"])


def test_serve_binds_loopback_and_reads_port() -> None:
    assert HOST == "127.0.0.1"
    assert resolve_port({"PORT": "5555"}) == 5555
    assert resolve_port({}) == 8000
    with pytest.raises(ValueError):
        resolve_port({"PORT": "70000"})
