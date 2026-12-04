"""The mission stream is not gated, so graph events must carry no rationale, resolver id,
token or secret."""

import json
from typing import Any

from backend.agent_runtime import KiroSpawnRequest
from tests.fixtures.network_app import (
    HUMAN,
    MASTER,
    OWNER_TOKEN,
    default_responder,
    network_app,
)
from tests.integration.test_network_graph_api import IMPL, build_mission, permission_body

FORBIDDEN_KEYS = {"rationale", "resolved_by", "secret", "token", "owner_token", "detail"}
RATIONALE = "owner approves this read, private reasoning"


async def test_graph_events_carry_no_rationale_or_secret_fields() -> None:
    import tempfile
    from pathlib import Path

    def responder(request: KiroSpawnRequest) -> dict[str, Any]:
        out = default_responder(request)
        if request.role == "permission-agent":
            out["structured_output"].update(
                outcome="DENY", approved_read_prefixes=[], rationale=RATIONALE
            )
        return out

    with tempfile.TemporaryDirectory() as tmp:
        async with network_app(Path(tmp), responder) as h:
            mission = await build_mission(h)
            with h.app.state.broadcaster.subscribe(mission) as queue:
                decision = (
                    await h.client.post(
                        f"/api/v1/permissions/{mission}/requests",
                        json=permission_body("req-1"),
                        headers=IMPL,
                    )
                ).json()
                url = f"/api/v1/permissions/{mission}/decisions/{decision['decision_id']}/resolve"
                ok = await h.client.post(
                    url, json={"outcome": "APPROVE", "rationale": RATIONALE}, headers=HUMAN
                )
                assert ok.status_code == 200, ok.text
                await h.client.put(
                    "/api/v1/settings/roles/master",
                    json={
                        "expected_version": 0,
                        "budget_ceiling_usd": "12.50",
                        "timeout_seconds": 90,
                        "max_retries": 3,
                        "max_challenge_rounds": 2,
                        "model": None,
                        "reason": RATIONALE,
                    },
                    headers=MASTER,
                )
                events = []
                while not queue.empty():
                    events.append(queue.get_nowait())
            graph_events = [e for e in events if e.event_type.startswith("graph.")]
            assert {e.event_type for e in graph_events} >= {
                "graph.edge_added",
                "graph.setting_changed",
            }

            def keys(value: Any) -> set[str]:
                if isinstance(value, dict):
                    return set(value) | {k for v in value.values() for k in keys(v)}
                if isinstance(value, list):
                    return {k for v in value for k in keys(v)}
                return set()

            for event in graph_events:
                assert not keys(event.payload) & FORBIDDEN_KEYS, event.payload
                text = json.dumps(event.payload)
                assert RATIONALE not in text and OWNER_TOKEN not in text
