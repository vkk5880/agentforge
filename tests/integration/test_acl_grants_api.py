from pathlib import Path
from typing import Any

import httpx
import pytest

from backend.contracts.permissions import HubZone
from tests.fixtures.network_app import GUARDIAN, HUMAN, MASTER, WORKER, network_app

URL = "/api/v1/settings/acl/grants"
GRANT: dict[str, Any] = {
    "role": "VERIFIER",
    "zone": "RESEARCH_LIBRARY",
    "path": "Research/Shared",
    "mode": "read",
    "reason": "verifier audits the shared notes",
}
IMPL = {**WORKER, "X-Assigned-Branch": "Research/Other", "X-Task-Id": "t1"}
SUB = {
    "X-Agent-Id": "sub-1",
    "X-Agent-Run-Id": "RUN-S",
    "X-Agent-Role": "SUBMASTER",
    "X-Assigned-Branch": "Research/Shared",
}
VERIFIER = {"X-Agent-Id": "ver-1", "X-Agent-Run-Id": "RUN-V", "X-Agent-Role": "VERIFIER"}


async def make_mission(h_client: httpx.AsyncClient, tmp_path: Path) -> str:
    created = await h_client.post(
        "/api/v1/missions", json={"title": "t", "raw_request": "build a shop"}
    )
    return str(created.json()["mission_id"])


async def read(client: httpx.AsyncClient, mission: str, headers: dict[str, str], path: str) -> int:
    r = await client.get(
        f"/api/v1/hub/{mission}/artifacts",
        params={"zone": "RESEARCH_LIBRARY", "branch_path": path},
        headers=headers,
    )
    return r.status_code


async def test_grant_takes_effect_and_revoke_removes_it(tmp_path: Path) -> None:
    async with network_app(tmp_path) as h:
        mission = await make_mission(h.client, tmp_path)
        await h.client.post(
            f"/api/v1/hub/{mission}/artifacts",
            params={"zone": "RESEARCH_LIBRARY", "branch_path": "Research/Shared/a.md"},
            json={"content": "notes"},
            headers=SUB,
        )
        path = "Research/Shared/a.md"
        assert await read(h.client, mission, VERIFIER, path) == 403
        created = await h.client.post(URL, json=GRANT, headers=HUMAN)
        assert created.status_code == 201, created.text
        grant = created.json()
        assert grant["granted_by"] == "alice" and grant["revoked"] is False
        assert await read(h.client, mission, VERIFIER, path) == 200
        assert await read(h.client, mission, VERIFIER, "Research/Private/b.md") == 403
        assert (await h.client.post(URL, json=GRANT, headers=HUMAN)).status_code == 409
        revoked = await h.client.delete(f"{URL}/{grant['id']}", headers=MASTER)
        assert revoked.status_code == 200 and revoked.json()["revoked_by"] == "master"
        assert await read(h.client, mission, VERIFIER, path) == 403
        again = await h.client.delete(f"{URL}/{grant['id']}", headers=HUMAN)
        assert again.status_code == 409
        assert (await h.client.delete(f"{URL}/999", headers=HUMAN)).status_code == 404
        assert (await h.client.get(URL)).json() == []
        assert len((await h.client.get(URL, params={"include_revoked": "true"})).json()) == 1
        actions = [a["action"] for a in (await h.client.get("/api/v1/settings/audit")).json()]
        assert actions == ["acl.revoke", "acl.grant"]


@pytest.mark.parametrize("headers", [{}, GUARDIAN, IMPL, VERIFIER, {"X-Principal": "agent"}])
async def test_only_master_or_human_owner_may_change_grants(
    tmp_path: Path, headers: dict[str, str]
) -> None:
    async with network_app(tmp_path) as h:
        r = await h.client.post(URL, json=GRANT, headers=headers)
        assert r.status_code == 403 and r.json()["code"] == "PRINCIPAL_FORBIDDEN"
        assert (await h.client.delete(f"{URL}/1", headers=headers)).status_code == 403
        assert (await h.client.get(URL)).json() == []


@pytest.mark.parametrize(
    ("patch", "code", "status"),
    [
        ({"role": "MISSION_GUARDIAN", "mode": "write"}, "GUARDIAN_READ_ONLY", 403),
        ({"path": "../etc"}, None, 422),
        ({"path": "Research/../../x"}, None, 422),
        ({"path": "tests/baseline/test_x.py"}, "ACL_GRANT_INVALID", 422),
        ({"path": "Research/secrets/key.txt"}, "ACL_GRANT_INVALID", 422),
        ({"zone": "MISSION_CHARTER"}, "ACL_GRANT_INVALID", 422),
        ({"zone": "ACCESS_CONTROL_DECISIONS", "mode": "write"}, "ACL_GRANT_INVALID", 422),
        ({"mode": "admin"}, None, 422),
        ({"role": "ROOT"}, None, 422),
        ({"reason": ""}, None, 422),
    ],
)
async def test_invalid_grants_are_refused(
    tmp_path: Path, patch: dict[str, str], code: str | None, status: int
) -> None:
    async with network_app(tmp_path) as h:
        r = await h.client.post(URL, json={**GRANT, **patch}, headers=HUMAN)
        assert r.status_code == status
        if code is not None:
            assert r.json()["code"] == code
        assert (await h.client.get(URL)).json() == []


async def test_guardian_can_hold_read_but_never_write(tmp_path: Path) -> None:
    async with network_app(tmp_path) as h:
        mission = await make_mission(h.client, tmp_path)
        read_grant = {**GRANT, "role": "MISSION_GUARDIAN", "path": "Research"}
        assert (await h.client.post(URL, json=read_grant, headers=HUMAN)).status_code == 201
        write = await h.client.post(
            f"/api/v1/hub/{mission}/artifacts",
            params={"zone": "RESEARCH_LIBRARY", "branch_path": "Research/x.md"},
            json={"content": "x"},
            headers=GUARDIAN,
        )
        assert write.status_code == 403


async def test_grant_publishes_event_and_zones_are_unchanged(tmp_path: Path) -> None:
    assert len(HubZone) == 7
    async with network_app(tmp_path) as h:
        mission = await make_mission(h.client, tmp_path)
        with h.app.state.broadcaster.subscribe(mission) as queue:
            await h.client.post(URL, json=GRANT, headers=HUMAN)
            event = queue.get_nowait()
        assert event.event_type == "graph.setting_changed"
        assert event.payload["scope"] == "acl_grant" and event.payload["change"] == "granted"
