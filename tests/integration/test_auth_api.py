"""API-key auth on the public API (architecture §7; NFR-3)."""

from typing import Any

import httpx
import pytest
from sqlalchemy import select, update
from tests.helpers import Org

from promotor import auth
from promotor.db.models import ApiKey
from promotor.db.session import session_scope
from promotor.runtime import Runtime

PROTECTED = [
    ("GET", "/v1/campaigns"),
    ("POST", "/v1/campaigns"),
    ("GET", "/v1/campaigns/00000000-0000-0000-0000-000000000000"),
    ("GET", "/v1/items/00000000-0000-0000-0000-000000000000"),
    ("GET", "/v1/items/00000000-0000-0000-0000-000000000000/versions"),
    ("GET", "/v1/blobs/" + "0" * 64),
    ("PUT", "/v1/items/00000000-0000-0000-0000-000000000000/content"),
    ("POST", "/v1/items/00000000-0000-0000-0000-000000000000/approve"),
    ("POST", "/v1/campaigns/00000000-0000-0000-0000-000000000000/assets/email/regenerate"),
    ("POST", "/v1/events/evt-1/changes"),
    ("GET", "/v1/audit"),
    ("PUT", "/v1/items/00000000-0000-0000-0000-000000000000/schedule"),
    ("POST", "/v1/items/00000000-0000-0000-0000-000000000000/pause"),
    ("POST", "/v1/events/evt-1/cancel-pending"),
    ("POST", "/v1/organisation/cancel-pending"),
    ("GET", "/v1/connections"),
    ("PUT", "/v1/connections/email"),
    ("DELETE", "/v1/connections/x"),
    ("POST", "/v1/connections/x/oauth/start"),
    ("POST", "/v1/events/evt-1/sales"),
    ("GET", "/v1/campaigns/00000000-0000-0000-0000-000000000000/proposals"),
    ("GET", "/v1/proposals/00000000-0000-0000-0000-000000000000"),
    ("POST", "/v1/proposals/00000000-0000-0000-0000-000000000000/accept"),
    ("POST", "/v1/proposals/00000000-0000-0000-0000-000000000000/reject"),
]


@pytest.mark.parametrize(("method", "path"), PROTECTED)
async def test_every_v1_route_needs_an_api_key(
    client: httpx.AsyncClient, org: Org, method: str, path: str
) -> None:
    response = await client.request(method, path)
    assert response.status_code == 401, path
    assert response.json()["error"] == "unauthorized"
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "authorization", ["Bearer ptk_not-a-real-key", "Bearer ", "Basic abc", "ptk_no_scheme"]
)
async def test_a_bad_key_is_a_401(client: httpx.AsyncClient, org: Org, authorization: str) -> None:
    response = await client.get("/v1/campaigns", headers={"Authorization": authorization})
    assert response.status_code == 401
    assert response.json()["error"] == "unauthorized"


async def test_a_valid_key_identifies_its_organisation(client: httpx.AsyncClient, org: Org) -> None:
    response = await client.get("/v1/campaigns", headers=org.headers)
    assert response.status_code == 200
    assert response.json() == {"campaigns": []}


async def test_only_the_hash_of_a_key_is_stored(rt: Runtime, org: Org) -> None:
    async with rt.sessionmaker() as session:
        [row] = (await session.scalars(select(ApiKey))).all()
    assert row.key_hash == auth.hash_api_key(org.api_key)
    assert org.api_key not in row.key_hash
    assert not any(org.api_key in str(value) for value in vars(row).values())


async def test_a_revoked_key_is_a_401(client: httpx.AsyncClient, rt: Runtime, org: Org) -> None:
    async with session_scope(rt.sessionmaker) as session:
        await session.execute(update(ApiKey).values(revoked_at=rt.clock.now()))
    response = await client.get("/v1/campaigns", headers=org.headers)
    assert response.status_code == 401


async def test_an_overlong_actor_is_a_400(client: httpx.AsyncClient, org: Org) -> None:
    response = await client.get("/v1/campaigns", headers={**org.headers, "X-Actor": "x" * 201})
    assert response.status_code == 400


async def test_health_and_metrics_need_no_key(client: httpx.AsyncClient) -> None:
    health = await client.get("/healthz")
    assert (health.status_code, health.json()) == (200, {"status": "ok"})
    metrics = await client.get("/metrics")
    assert metrics.status_code == 200
    assert "promotor_webhook_deliveries_total" in metrics.text


async def test_the_oauth_callback_needs_no_key(client: httpx.AsyncClient) -> None:
    # The platform's redirect cannot carry an API key; the organisation comes from `state`.
    # (That the route exists is checked while it is a stub, in `test_stub_routes_a5.py`.)
    response = await client.get(
        "/v1/connections/x/oauth/callback", params={"state": "s", "code": "c"}
    )
    assert response.status_code not in (401, 404, 405)


async def test_a_request_is_committed_before_its_response_is_sent(
    client: httpx.AsyncClient, org: Org, event: dict[str, Any], rt: Runtime
) -> None:
    created = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    assert created.status_code == 201
    # A separate session already sees the committed campaign.
    assert (
        await client.get(f"/v1/campaigns/{created.json()['id']}", headers=org.headers)
    ).status_code == 200
