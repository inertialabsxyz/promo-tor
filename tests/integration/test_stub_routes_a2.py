"""Phase A.2's routes exist and answer `501` until A.2 lands (architecture §3.1, §7).

Phase A.2 owns this file: delete it in the change that implements the schedule routes.
"""

from typing import Any

import httpx
import pytest
from tests.helpers import Org
from tests.stub_checks import assert_route_is_stubbed

ZERO = "00000000-0000-0000-0000-000000000000"

CALLS: list[tuple[str, str, dict[str, Any] | None]] = [
    ("PUT", f"/v1/items/{ZERO}/schedule", {"scheduled_at": "2030-01-01T10:00:00+00:00"}),
    ("PUT", f"/v1/items/{ZERO}/schedule", {"publish_now": True}),
    ("POST", f"/v1/items/{ZERO}/pause", None),
    ("POST", f"/v1/items/{ZERO}/resume", None),
    ("POST", f"/v1/items/{ZERO}/cancel", None),
    ("POST", "/v1/events/evt-1/cancel-pending", None),
    ("POST", "/v1/organisation/cancel-pending", None),
]


@pytest.mark.parametrize(("method", "path", "body"), CALLS)
async def test_the_route_exists_and_answers_501(
    client: httpx.AsyncClient, org: Org, method: str, path: str, body: dict[str, Any] | None
) -> None:
    response = await client.request(method, path, json=body, headers=org.headers)
    assert_route_is_stubbed(response, "A.2")
