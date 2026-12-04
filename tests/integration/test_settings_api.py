from pathlib import Path
from typing import Any

import pytest

from tests.fixtures.network_app import GUARDIAN, HUMAN, MASTER, WORKER, network_app

BODY: dict[str, Any] = {
    "expected_version": 0,
    "budget_ceiling_usd": "12.50",
    "timeout_seconds": 90,
    "max_retries": 3,  # the defaults: no role may change the loop limits
    "max_challenge_rounds": 2,
    "model": "claude-sonnet-4",
    "reason": "tighten the planner",
}


async def test_list_and_get_defaults(tmp_path: Path) -> None:
    async with network_app(tmp_path) as h:
        roles = (await h.client.get("/api/v1/settings/roles")).json()
        assert len(roles) == 22
        planner = next(r for r in roles if r["role"] == "implementation-planner")
        assert planner["version"] == 0 and planner["source"] == "default"
        assert planner["max_retries"] == 3 and planner["max_challenge_rounds"] == 2
        assert (await h.client.get("/api/v1/settings/roles/nope")).status_code == 404


async def test_put_versions_audits_and_conflicts(tmp_path: Path) -> None:
    async with network_app(tmp_path) as h:
        url = "/api/v1/settings/roles/implementation-planner"
        ok = await h.client.put(url, json={**BODY, "timeout_seconds": 100}, headers=HUMAN)
        assert ok.status_code == 200, ok.text
        saved = ok.json()
        assert saved["version"] == 1 and saved["source"] == "override"
        assert saved["budget_ceiling_usd"] == "12.50" and saved["updated_by"] == "alice"
        stale = await h.client.put(url, json={**BODY, "timeout_seconds": 100}, headers=HUMAN)
        assert stale.status_code == 409
        assert stale.json()["code"] == "SETTINGS_VERSION_CONFLICT"
        assert stale.json()["current_version"] == 1
        second = await h.client.put(
            url,
            json={**BODY, "expected_version": 1, "timeout_seconds": 110, "reason": "more"},
            headers=MASTER,
        )
        assert second.json()["version"] == 2
        history = (await h.client.get(f"{url}/history")).json()
        assert [v["version"] for v in history] == [2, 1]
        assert history[1]["author"] == "alice" and history[0]["author"] == "master"
        audit = (await h.client.get("/api/v1/settings/audit")).json()
        assert [a["action"] for a in audit] == ["role_settings.update"] * 2
        assert audit[1]["detail"]["changes"]["timeout_seconds"] == [5, 100]


@pytest.mark.parametrize(
    "patch",
    [
        {"budget_ceiling_usd": "0"},
        {"budget_ceiling_usd": "1.1234567"},
        {"budget_ceiling_usd": "1000000"},
        {"timeout_seconds": 1},
        {"max_retries": 0},
        {"max_challenge_rounds": 11},
        {"reason": "  "},
        {"unknown": 1},
        {"model": "bad model!"},
    ],
)
async def test_put_rejects_out_of_bounds(tmp_path: Path, patch: dict[str, Any]) -> None:
    async with network_app(tmp_path) as h:
        r = await h.client.put(
            "/api/v1/settings/roles/master", json={**BODY, **patch}, headers=HUMAN
        )
        assert r.status_code == 422


async def test_put_authorization(tmp_path: Path) -> None:
    async with network_app(tmp_path) as h:
        url = "/api/v1/settings/roles/master"
        for headers in ({}, GUARDIAN, WORKER, {"X-Principal": "someone"}):
            r = await h.client.put(url, json=BODY, headers=headers)
            assert r.status_code == 403 and r.json()["code"] == "PRINCIPAL_FORBIDDEN"
        mixed = await h.client.put(url, json=BODY, headers={**HUMAN, **GUARDIAN})
        assert mixed.status_code == 403
        assert (await h.client.get(url)).json()["version"] == 0


async def test_model_must_be_in_live_gateway_list(tmp_path: Path) -> None:
    async with network_app(tmp_path) as h:
        url = "/api/v1/settings/roles/master"
        unknown = await h.client.put(url, json={**BODY, "model": "gpt-nope"}, headers=HUMAN)
        assert unknown.status_code == 422 and unknown.json()["code"] == "INVALID_MODEL"
        h.fake.models_status = 503
        down = await h.client.put(url, json=BODY, headers=HUMAN)
        assert down.status_code == 503 and down.json()["code"] == "GATEWAY_UNAVAILABLE"
        assert down.json()["gateway_code"] == "harness_signed_out"
        no_model = await h.client.put(url, json={**BODY, "model": None}, headers=HUMAN)
        assert no_model.status_code == 200  # limits can change while the gateway is down


async def test_models_and_catalog_proxy(tmp_path: Path) -> None:
    async with network_app(tmp_path) as h:
        models = (await h.client.get("/api/v1/settings/models")).json()["models"]
        assert [m["name"] for m in models] == ["auto", "claude-sonnet-4", "claude-opus-4"]
        catalog = (await h.client.get("/api/v1/settings/agents/catalog")).json()["catalog"]
        assert "bots" in catalog
        h.fake.models_status = 503
        down = await h.client.get("/api/v1/settings/models")
        assert down.status_code == 503 and down.json()["code"] == "GATEWAY_UNAVAILABLE"


async def test_saved_settings_reach_the_gateway_spawn(tmp_path: Path) -> None:
    async with network_app(tmp_path) as h:
        await h.client.put("/api/v1/settings/roles/clarifier", json=BODY, headers=HUMAN)
        created = await h.client.post(
            "/api/v1/missions", json={"title": "t", "raw_request": "build a shop"}
        )
        assert created.status_code == 201, created.text
        clarifier = [b for b in h.fake.spawn_bodies if b["agent"].endswith("--clarifier")]
        master = [b for b in h.fake.spawn_bodies if b["agent"].endswith("--master")]
        assert clarifier and clarifier[0]["model"] == "claude-sonnet-4"
        assert all("model" not in b for b in master)


async def test_put_publishes_setting_changed_event(tmp_path: Path) -> None:
    async with network_app(tmp_path) as h:
        created = await h.client.post(
            "/api/v1/missions", json={"title": "t", "raw_request": "build a shop"}
        )
        mission_id = created.json()["mission_id"]
        with h.app.state.broadcaster.subscribe(mission_id) as queue:
            await h.client.put(
                "/api/v1/settings/roles/master", json={**BODY, "model": None}, headers=HUMAN
            )
            event = queue.get_nowait()
        assert event.event_type == "graph.setting_changed"
        assert event.payload["role"] == "master" and event.payload["version"] == 1
        assert "budget_ceiling_usd" in event.payload["changed_fields"]


async def test_limits_no_loop_reads_are_read_only(tmp_path: Path) -> None:
    async with network_app(tmp_path) as h:
        roles = {r["role"]: r for r in (await h.client.get("/api/v1/settings/roles")).json()}
        assert roles["architect"]["max_retries_editable"] is False
        assert roles["architect"]["max_challenge_rounds_editable"] is False
        for role in ("implementation-planner", "research-verifier"):
            assert roles[role]["max_retries_editable"] is False
            assert roles[role]["max_challenge_rounds_editable"] is False
        for patch in ({"max_retries": 5}, {"max_challenge_rounds": 5}):
            r = await h.client.put(
                "/api/v1/settings/roles/architect", json={**BODY, **patch}, headers=HUMAN
            )
            assert r.status_code == 422 and r.json()["code"] == "SETTING_NOT_CONSUMED"
        for role in ("implementation-planner", "research-verifier"):
            r = await h.client.put(
                f"/api/v1/settings/roles/{role}", json={**BODY, "max_retries": 6}, headers=HUMAN
            )
            assert r.status_code == 422 and r.json()["code"] == "SETTING_NOT_CONSUMED"
        # the stored value still shows, and an unchanged limit lets other fields save
        ok = await h.client.put(
            "/api/v1/settings/roles/implementation-planner", json=BODY, headers=HUMAN
        )
        assert ok.status_code == 200 and ok.json()["max_retries"] == 3
