"""Regenerating an asset through promo-kit (FR-2; architecture §7, §9)."""

from typing import Any

import httpx
from tests.fakes.promokit import FakePromoKit
from tests.helpers import Org, approve, find_item, force_published, get_item

from promotor import hashing
from promotor.runtime import Runtime


async def _regenerate(
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    asset: str,
    body: dict[str, Any] | None = None,
) -> httpx.Response:
    return await client.post(
        f"/v1/campaigns/{campaign['id']}/assets/{asset}/regenerate",
        json=body,
        headers=org.headers,
    )


async def test_regenerate_email_with_a_hint(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], promokit: FakePromoKit
) -> None:
    response = await _regenerate(client, org, campaign, "email", {"tweak_hint": "more playful"})
    assert response.status_code == 200
    email = find_item(response.json(), "email")
    assert email["version_no"] == 2
    assert "more playful" in email["content"]["subject"]

    path, body = promokit.requests[-1]
    assert path == "/promokit/regenerate"
    assert body["asset"] == "email"
    assert body["options"]["tweakHint"] == "more playful"
    assert body["event"]["title"] == campaign["event"]["title"]

    versions = (await client.get(f"/v1/items/{email['id']}/versions", headers=org.headers)).json()[
        "versions"
    ]
    assert [v["source"] for v in versions] == ["generated", "regenerated"]


async def test_regenerate_needs_no_body(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    response = await _regenerate(client, org, campaign, "landing")
    assert response.status_code == 200
    assert find_item(response.json(), "landing")["version_no"] == 2


async def test_regenerate_social_updates_every_variant(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    response = await _regenerate(client, org, campaign, "social")
    social = [i for i in response.json()["items"] if i["kind"] == "social"]
    assert len(social) == 6
    assert all(i["version_no"] == 2 for i in social)
    instagram = find_item(response.json(), "social", "instagram", "mid")
    assert instagram["content"]["text"] == "mid post for instagram (v2)"
    # The poster hash is carried over, so the content hash still covers the image.
    assert (
        instagram["content"]["poster_sha256"] == find_item(campaign, "poster")["content"]["sha256"]
    )


async def test_regenerate_one_social_variant(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    target = find_item(campaign, "social", "x", "lastcall")
    response = await _regenerate(client, org, campaign, "social", {"item_ids": [target["id"]]})
    assert response.status_code == 200
    versions = {
        (i["platform"], i["variant"]): i["version_no"]
        for i in response.json()["items"]
        if i["kind"] == "social"
    }
    assert versions.pop(("x", "lastcall")) == 2
    assert set(versions.values()) == {1}


async def test_item_ids_must_belong_to_the_asset_and_the_campaign(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    email = find_item(campaign, "email")
    wrong_kind = await _regenerate(client, org, campaign, "social", {"item_ids": [email["id"]]})
    assert wrong_kind.status_code == 400
    unknown = await _regenerate(
        client, org, campaign, "social", {"item_ids": ["00000000-0000-0000-0000-000000000000"]}
    )
    assert unknown.status_code == 404


async def test_regenerate_fills_in_an_errored_asset(
    client: httpx.AsyncClient, org: Org, event: dict[str, Any], promokit: FakePromoKit
) -> None:
    promokit.asset_errors = {"social": "LLM timed out"}
    campaign = (
        await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    ).json()
    promokit.asset_errors = {}
    response = await _regenerate(client, org, campaign, "social")
    social = [i for i in response.json()["items"] if i["kind"] == "social"]
    assert all(i["asset_status"] == "ok" and i["version_no"] == 1 for i in social)


async def test_a_failed_regeneration_is_a_502_and_changes_nothing(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], promokit: FakePromoKit
) -> None:
    promokit.asset_errors = {"email": "LLM timed out"}
    response = await _regenerate(client, org, campaign, "email")
    assert response.status_code == 502
    assert response.json() == {"error": "promokit_asset_error", "details": "LLM timed out"}

    promokit.asset_errors = {}
    promokit.unreachable = True
    assert (await _regenerate(client, org, campaign, "email")).status_code == 502

    email = find_item(campaign, "email")
    assert await get_item(client, org, email["id"]) == email


async def test_regenerating_the_poster_stores_the_new_image_and_updates_dependents(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], promokit: FakePromoKit
) -> None:
    response = await _regenerate(client, org, campaign, "poster")
    assert response.status_code == 200
    after = response.json()
    new_sha = hashing.sha256_hex(promokit.poster_png(2))
    poster = find_item(after, "poster")
    assert poster["content"]["sha256"] == new_sha
    assert poster["version_no"] == 2
    assert poster["status"] == "draft"

    landing = find_item(after, "landing")
    assert landing["content"]["poster_sha256"] == new_sha
    versions = (
        await client.get(f"/v1/items/{landing['id']}/versions", headers=org.headers)
    ).json()["versions"]
    assert [v["source"] for v in versions] == ["generated", "derived"]
    for variant in ("announce", "mid", "lastcall"):
        assert find_item(after, "social", "instagram", variant)["content"]["poster_sha256"] == (
            new_sha
        )
        # X posts are text only: a new poster does not touch them.
        assert find_item(after, "social", "x", variant)["version_no"] == 1
    assert find_item(after, "email")["version_no"] == 1


async def test_published_items_are_left_alone(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], rt: Runtime
) -> None:
    published = await approve(client, org, find_item(campaign, "social", "x", "announce"))
    await force_published(rt, published["id"])

    # Regenerating the whole asset skips what is already out...
    response = await _regenerate(client, org, campaign, "social")
    assert response.status_code == 200
    assert find_item(response.json(), "social", "x", "announce")["version_no"] == 1
    assert find_item(response.json(), "social", "x", "mid")["version_no"] == 2

    # ...and asking for it by name is a conflict.
    explicit = await _regenerate(client, org, campaign, "social", {"item_ids": [published["id"]]})
    assert explicit.status_code == 409
    assert explicit.json()["error"] == "not_editable"


async def test_unknown_asset_is_a_400(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    assert (await _regenerate(client, org, campaign, "video")).status_code == 400
