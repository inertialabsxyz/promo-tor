"""Poster images for review (architecture §7)."""

from typing import Any

import httpx
from tests.fakes.promokit import FakePromoKit
from tests.helpers import Org, find_item, make_org

from promotor import hashing
from promotor.runtime import Runtime


async def test_the_poster_image_is_served_by_its_hash(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], promokit: FakePromoKit
) -> None:
    sha256 = find_item(campaign, "poster")["content"]["sha256"]
    # The same hash is what the items that show the poster carry.
    assert find_item(campaign, "landing")["content"]["poster_sha256"] == sha256

    response = await client.get(f"/v1/blobs/{sha256}", headers=org.headers)
    assert response.status_code == 200
    assert response.content == promokit.poster_png(1)
    assert hashing.sha256_hex(response.content) == sha256
    assert response.headers["content-type"] == "image/png"
    assert response.headers["etag"] == f'"{sha256}"'
    assert response.headers["cache-control"].startswith("private")
    assert response.headers["x-content-type-options"] == "nosniff"


async def test_an_earlier_poster_stays_viewable_after_it_is_regenerated(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], promokit: FakePromoKit
) -> None:
    first = find_item(campaign, "poster")["content"]["sha256"]
    regenerated = await client.post(
        f"/v1/campaigns/{campaign['id']}/assets/poster/regenerate", headers=org.headers
    )
    second = find_item(regenerated.json(), "poster")["content"]["sha256"]
    assert second != first
    # Prior versions are retained (FR-2), so their image is too.
    for sha256, generation in ((first, 1), (second, 2)):
        response = await client.get(f"/v1/blobs/{sha256}", headers=org.headers)
        assert response.content == promokit.poster_png(generation)


async def test_another_organisation_cannot_read_the_poster(
    client: httpx.AsyncClient, rt: Runtime, campaign: dict[str, Any]
) -> None:
    sha256 = find_item(campaign, "poster")["content"]["sha256"]
    other = await make_org(rt, "Another centre")
    response = await client.get(f"/v1/blobs/{sha256}", headers=other.headers)
    assert response.status_code == 404
    assert response.json() == {"error": "blob_not_found", "details": {"sha256": sha256}}


async def test_two_organisations_with_the_same_poster_can_each_read_it(
    client: httpx.AsyncClient,
    rt: Runtime,
    org: Org,
    campaign: dict[str, Any],
    event: dict[str, Any],
    promokit: FakePromoKit,
) -> None:
    # Identical bytes are stored once; access is by each organisation's own poster versions.
    promokit.generation = 0
    other = await make_org(rt, "Another centre")
    theirs = await client.post("/v1/campaigns", json={"event": event}, headers=other.headers)
    sha256 = find_item(theirs.json(), "poster")["content"]["sha256"]
    assert sha256 == find_item(campaign, "poster")["content"]["sha256"]
    for headers in (org.headers, other.headers):
        assert (await client.get(f"/v1/blobs/{sha256}", headers=headers)).status_code == 200


async def test_unknown_malformed_and_unauthenticated_requests(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    sha256 = find_item(campaign, "poster")["content"]["sha256"]
    assert (await client.get(f"/v1/blobs/{'0' * 64}", headers=org.headers)).status_code == 404
    assert (await client.get("/v1/blobs/not-a-hash", headers=org.headers)).status_code == 400
    assert (await client.get(f"/v1/blobs/{sha256}")).status_code == 401
