"""The owner token gates every settings, graph and state-changing governance route."""

from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.fixtures.network_app import (
    HUMAN,
    MASTER,
    OWNER,
    OWNER_TOKEN,
    NetworkHarness,
    network_app,
)
from tests.integration.test_network_graph_api import build_mission

BODY = {
    "expected_version": 0,
    "budget_ceiling_usd": "5",
    "timeout_seconds": 60,
    "max_retries": 3,
    "max_challenge_rounds": 2,
    "model": None,
    "reason": "r",
}
GRANT = {"role": "VERIFIER", "zone": "SUMMARY_NOTES", "path": "n", "mode": "read", "reason": "r"}


def routes(mission: str) -> list[tuple[str, str, Any]]:
    return [
        ("GET", "/api/v1/settings/roles", None),
        ("GET", "/api/v1/settings/roles/master", None),
        ("GET", "/api/v1/settings/roles/master/history", None),
        ("PUT", "/api/v1/settings/roles/master", BODY),
        ("GET", "/api/v1/settings/models", None),
        ("GET", "/api/v1/settings/agents/catalog", None),
        ("GET", "/api/v1/settings/audit", None),
        ("GET", "/api/v1/settings/acl/grants", None),
        ("POST", "/api/v1/settings/acl/grants", GRANT),
        ("DELETE", "/api/v1/settings/acl/grants/1", None),
        ("GET", f"/api/v1/missions/{mission}/graph", None),
        ("GET", f"/api/v1/missions/{mission}/tasks/graph", None),
        ("POST", f"/api/v1/missions/{mission}/graph/gates/ARCHITECTURE/enforce", None),
        ("POST", f"/api/v1/permissions/{mission}/decisions/d1/resolve", {"outcome": "DENY"}),
    ]


def bare(h: NetworkHarness, headers: dict[str, str]) -> httpx.AsyncClient:
    """A client that does not carry the harness default token."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=h.app), base_url="http://test", headers=headers
    )


@pytest.mark.parametrize("token", [None, "", "wrong", OWNER_TOKEN + "x", OWNER_TOKEN[:-1]])
async def test_every_protected_route_refuses_a_missing_or_wrong_token(
    tmp_path: Path, token: str | None
) -> None:
    async with network_app(tmp_path) as h:
        mission = await build_mission(h)
        headers = {**HUMAN, **MASTER}
        if token is not None:
            headers["X-Owner-Token"] = token
        async with bare(h, headers) as client:
            for method, url, body in routes(mission):
                r = await client.request(method, url, json=body)
                assert r.status_code == 403, (method, url, r.text)
                assert r.json()["code"] == "OWNER_TOKEN_INVALID"
                assert OWNER_TOKEN not in r.text


async def test_identity_headers_alone_do_not_make_an_owner(tmp_path: Path) -> None:
    async with network_app(tmp_path) as h:
        async with bare(h, HUMAN) as client:
            r = await client.put("/api/v1/settings/roles/master", json=BODY)
        assert r.status_code == 403 and r.json()["code"] == "OWNER_TOKEN_INVALID"
        assert (await h.client.get("/api/v1/settings/roles/master")).json()["version"] == 0


async def test_valid_token_still_needs_master_or_owner_identity(tmp_path: Path) -> None:
    async with network_app(tmp_path) as h:
        async with bare(h, OWNER) as client:
            r = await client.put("/api/v1/settings/roles/master", json=BODY)
            assert r.status_code == 403 and r.json()["code"] == "PRINCIPAL_FORBIDDEN"
            ok = await client.put("/api/v1/settings/roles/master", json=BODY, headers=HUMAN)
            assert ok.status_code == 200
            assert OWNER_TOKEN not in ok.text
            reads = await client.get("/api/v1/settings/audit")
            assert reads.status_code == 200 and OWNER_TOKEN not in reads.text


@pytest.mark.parametrize("unset", [None, ""])
async def test_unset_token_fails_closed(tmp_path: Path, unset: str | None) -> None:
    async with network_app(tmp_path, owner_token=unset) as h:
        mission = await build_mission(h)
        for headers in ({**HUMAN, **OWNER}, {**HUMAN, "X-Owner-Token": ""}, HUMAN):
            async with bare(h, headers) as client:
                for method, url, body in routes(mission):
                    r = await client.request(method, url, json=body)
                    assert r.status_code == 503, (method, url, r.text)
                    assert r.json()["code"] == "OWNER_TOKEN_NOT_CONFIGURED"
        # unprotected routes keep working
        assert (await h.client.get("/api/v1/health")).status_code == 200


def test_the_token_is_a_secret_in_settings_repr() -> None:
    from pydantic import SecretStr

    from backend.config import Settings

    settings = Settings(owner_token=SecretStr(OWNER_TOKEN))
    assert OWNER_TOKEN not in repr(settings) and OWNER_TOKEN not in settings.model_dump_json()
