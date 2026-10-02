"""Phase A.5's routes exist and answer `501` until A.5 lands (architecture §3.1, §7).

Phase A.5 owns this file: delete it in the change that implements the OAuth routes.
"""

import httpx
from tests.helpers import Org
from tests.stub_checks import assert_route_is_stubbed


async def test_oauth_start_exists_and_answers_501(client: httpx.AsyncClient, org: Org) -> None:
    response = await client.post("/v1/connections/x/oauth/start", headers=org.headers)
    assert_route_is_stubbed(response, "A.5")


async def test_the_oauth_callback_reaches_its_stub_without_a_key(
    client: httpx.AsyncClient,
) -> None:
    response = await client.get(
        "/v1/connections/x/oauth/callback", params={"state": "s", "code": "c"}
    )
    assert_route_is_stubbed(response, "A.5")
