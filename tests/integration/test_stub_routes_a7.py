"""Phase A.7's routes exist and answer `501` until A.7 lands (architecture §3.1, §7).

Phase A.7 owns this file: delete it in the change that implements the sales and proposal routes.
"""

from typing import Any

import httpx
import pytest
from tests.conftest import SignedPost
from tests.helpers import Org
from tests.stub_checks import assert_route_is_stubbed

ZERO = "00000000-0000-0000-0000-000000000000"

CALLS: list[tuple[str, str, dict[str, Any] | None]] = [
    ("GET", f"/v1/campaigns/{ZERO}/proposals", None),
    ("GET", f"/v1/proposals/{ZERO}", None),
    ("POST", f"/v1/proposals/{ZERO}/accept", {"content_hash": "0" * 64}),
    ("POST", f"/v1/proposals/{ZERO}/reject", {"reason": "not our tone"}),
]


@pytest.mark.parametrize(("method", "path", "body"), CALLS)
async def test_the_route_exists_and_answers_501(
    client: httpx.AsyncClient, org: Org, method: str, path: str, body: dict[str, Any] | None
) -> None:
    response = await client.request(method, path, json=body, headers=org.headers)
    assert_route_is_stubbed(response, "A.7")


async def test_the_sales_webhook_is_signed_and_reaches_its_stub(
    signed_post: SignedPost, client: httpx.AsyncClient, org: Org
) -> None:
    body = {"tickets_sold": 40, "capacity": 100, "as_of": "2026-10-02T09:00:00Z"}
    unsigned = await client.post("/v1/events/evt-1/sales", json=body, headers=org.headers)
    assert unsigned.status_code == 401
    assert_route_is_stubbed(await signed_post("/v1/events/evt-1/sales", body), "A.7")
