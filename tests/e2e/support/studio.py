"""Scripted Kiro agents for the end-to-end suite.

This is the only fake in the e2e stack. It answers at the Kiro gateway boundary: given a spawn
request it returns the structured output a real agent would have produced. Everything above the
gateway (backend, services, database, UI, MCP server) is real production code.

Responses are stateless and keyed by role and the ``[mode:...]`` marker in the objective, so the
same studio can serve the seed script in-process and the HTTP gateway server across many tests.
"""

import json
import re
from pathlib import Path
from typing import Any

from backend.agent_runtime import KiroSpawnRequest
from tests.fixtures.m4_seed import architect_handler, workdir_of

ROOT = Path(__file__).resolve().parents[3]
DEMO_PATH = ROOT / "tests" / "fixtures" / "demo_missions.json"
SCENARIO: dict[str, Any] = json.loads(DEMO_PATH.read_text(encoding="utf-8"))["scenario"]

FAIL_MARKER = "[e2e:gateway-fail]"
_MODE = re.compile(r"\[mode:([a-z0-9-]+)\]")
_ALERT_SOURCE = re.compile(r'<untrusted_data source_id="([^"]+)">(.*?)</untrusted_data>', re.DOTALL)
_FACTS = re.compile(r"Request facts:\n(\{.*\})", re.DOTALL)


class GatewayFailure(Exception):
    """Raised to simulate the Kiro gateway being unavailable for one request."""


class _Packet:
    """The minimal packet shape the shared architect and workdir helpers read."""

    def __init__(self, objective: str) -> None:
        self.objective = objective


def wire(*waves: list[str]) -> dict[str, Any]:
    return {
        "waves": [
            [{"task_id": t, "worker_role": "implementer", "risk": "low"} for t in w] for w in waves
        ],
        "rationale": "scripted",
    }


def _guardian(payload: dict[str, Any]) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    for raw in payload["untrusted_sources"]:
        match = _ALERT_SOURCE.search(raw)
        if match is None:
            continue
        body = json.loads(match.group(2).replace("&lt;", "<"))
        if "research/auth/p1" in body["summary"]:
            findings.append(
                {
                    "alert_id": match.group(1),
                    "confirmed": True,
                    "finding_type": body["finding_type"],
                    "title": SCENARIO["drift"]["title"],
                    "description": body["summary"],
                    "recommended_action": "Route to the Architect for scope repair",
                }
            )
    return {"findings": findings}


def _permission(payload: dict[str, Any]) -> dict[str, Any]:
    match = _FACTS.search(payload["objective"])
    facts: dict[str, Any] = json.loads(match.group(1)) if match else {}
    request_id = str(facts.get("request_id", "")).lower()
    path = str(facts.get("requested_path", ""))
    if "approve" in request_id:
        return {
            "outcome": "APPROVE",
            "rationale": f"Read access to {path} is the smallest scope that fits the task.",
            "approved_read_prefixes": [path],
            "approved_write_prefixes": [],
        }
    if "alt" in request_id:
        return {
            "outcome": "ALTERNATIVE",
            "rationale": "Raw payments research is out of branch; use the verified summary.",
            "alternative_summary_path": SCENARIO["permission"]["summary_branch"],
            "approved_read_prefixes": [],
            "approved_write_prefixes": [],
        }
    return {
        "outcome": "DENY",
        "rationale": "The request is not needed for the stated task and widens access.",
        "approved_read_prefixes": [],
        "approved_write_prefixes": [],
    }


class Studio:
    def respond(self, request: KiroSpawnRequest) -> dict[str, Any]:
        payload: dict[str, Any] = json.loads(request.task_payload_json)
        objective = str(payload["objective"])
        if FAIL_MARKER in objective:
            raise GatewayFailure("scripted gateway outage")
        found = _MODE.search(objective)
        mode = found.group(1) if found else ""
        return {
            "summary": f"{request.role} ok",
            "structured_output": self._output(request.role, mode, payload, objective),
        }

    def _output(
        self, role: str, mode: str, payload: dict[str, Any], objective: str
    ) -> dict[str, Any]:
        if mode.startswith("qa-"):
            return {"passed": True, "findings": []}
        if mode == "implement":
            (workdir_of(_Packet(objective)) / "feature.py").write_text("x = 1\n", encoding="utf-8")
            return {"status": "DONE", "summary": "done", "issue_type": "", "issue_detail": ""}
        if role == "clarifier":
            # Ask once; as soon as an answered turn is part of the packet the request is ready.
            if payload["authorized_notes"]:
                return dict(SCENARIO["clarifier"][1])
            return dict(SCENARIO["clarifier"][0])
        if role == "master":
            return dict(SCENARIO["charter"])
        if role == "permission-agent":
            return _permission(payload)
        if role == "mission-guardian":
            return _guardian(payload)
        if role == "verifier":
            return {"passed": True, "summary": "fix confirmed", "defect_notes": []}
        if role == "architect":
            return architect_handler()(_Packet(f"[mode:{mode}]"))
        if role == "ai-scheduler" and mode == "schedule-propose":
            return wire(["t-catalog"])
        raise ValueError(f"no scripted response for role {role!r} mode {mode!r}")
