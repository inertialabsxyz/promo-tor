"""Phase A.4's routes exist and answer `501` until A.4 lands (architecture §3.1, §7).

Phase A.4 owns this file: delete it in the change that implements the connection routes.
"""

from typing import Any

import httpx
import pytest
from tests.helpers import Org
from tests.stub_checks import assert_route_is_stubbed

CALLS: list[tuple[str, str, dict[str, Any] | None]] = [
    ("GET", "/v1/connections", None),
    ("DELETE", "/v1/connections/email", None),
    (
        "PUT",
        "/v1/connections/email",
        {"api_key": "re_test_key", "from_address": "news@centre.test"},
    ),
]


@pytest.mark.parametrize(("method", "path", "body"), CALLS)
async def test_the_route_exists_and_answers_501(
    client: httpx.AsyncClient, org: Org, method: str, path: str, body: dict[str, Any] | None
) -> None:
    response = await client.request(method, path, json=body, headers=org.headers)
    assert_route_is_stubbed(response, "A.4")
