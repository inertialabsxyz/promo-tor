"""Instagram's OAuth route exists and answers `501` until A.6 lands (architecture §3.1, §7).

Phase A.6 owns this file: delete it in the change that implements Instagram's OAuth provider.
The check is on the status only, so it holds both before and after A.5 builds the shared
OAuth helpers.
"""

import httpx
from tests.helpers import Org


async def test_instagram_oauth_start_exists_and_answers_501(
    client: httpx.AsyncClient, org: Org
) -> None:
    response = await client.post("/v1/connections/instagram/oauth/start", headers=org.headers)
    assert response.status_code == 501, response.text
    assert response.json()["error"] == "not_implemented"
