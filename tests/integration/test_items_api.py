"""Reading and editing items (FR-2; architecture §5, §7)."""

from typing import Any

import httpx
import pytest
from tests.helpers import Org, approve, find_item, force_published, get_item

from promotor import hashing
from promotor.runtime import Runtime


async def _edit(
    client: httpx.AsyncClient, org: Org, item: dict[str, Any], content: dict[str, Any]
) -> httpx.Response:
    return await client.put(
        f"/v1/items/{item['id']}/content", json={"content": content}, headers=org.headers
    )


async def test_get_item(client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]) -> None:
    item = find_item(campaign, "email")
    assert await get_item(client, org, item["id"]) == item
    missing = await client.get(
        "/v1/items/00000000-0000-0000-0000-000000000000", headers=org.headers
    )
    assert missing.status_code == 404
    assert missing.json()["error"] == "item_not_found"


async def test_edit_creates_a_new_version_and_keeps_the_old_one(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    item = find_item(campaign, "social", "x", "announce")
    response = await _edit(client, org, item, {"text": "Doors at 7 — see you there"})
    assert response.status_code == 200
    edited = response.json()
    assert edited["version_no"] == 2
    assert edited["content"] == {"text": "Doors at 7 — see you there"}
    assert edited["content_hash"] == hashing.content_hash(edited["content"])
    assert edited["content_hash"] != item["content_hash"]

    versions = (await client.get(f"/v1/items/{item['id']}/versions", headers=org.headers)).json()[
        "versions"
    ]
    assert [(v["version_no"], v["source"], v["created_by"]) for v in versions] == [
        (1, "generated", "staff-42"),
        (2, "edited", "staff-42"),
    ]
    assert versions[0]["content"] == item["content"]
    assert versions[1]["id"] == edited["current_version_id"]


async def test_edit_stores_nfc_normalised_text(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    item = find_item(campaign, "social", "x", "announce")
    edited = (await _edit(client, org, item, {"text": "Café night"})).json()
    assert edited["content"]["text"] == "Café night"
    assert edited["content_hash"] == hashing.content_hash({"text": "Café night"})


async def test_editing_keeps_the_fields_promotor_owns(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    instagram = find_item(campaign, "social", "instagram", "announce")
    edited = (await _edit(client, org, instagram, {"text": "New caption"})).json()
    assert edited["content"] == {
        "text": "New caption",
        "poster_sha256": instagram["content"]["poster_sha256"],
    }

    landing = find_item(campaign, "landing")
    response = await _edit(
        client,
        org,
        landing,
        {
            "meta_title": "New title",
            "meta_description": "New description",
            "body_html": "<p>New</p>",
            "json_ld": {"@type": "Event"},
        },
    )
    assert response.status_code == 200
    content = response.json()["content"]
    assert content["meta_title"] == "New title"
    assert content["poster_sha256"] == landing["content"]["poster_sha256"]
    assert content["template_version"] == landing["content"]["template_version"]
    # Set by promo-tor, never by the caller: an edit keeps the facts of the page.
    assert content["facts"] == landing["content"]["facts"]


async def test_an_edit_cannot_set_the_facts_of_a_landing_page(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    landing = find_item(campaign, "landing")
    content = {
        name: landing["content"][name]
        for name in ("meta_title", "meta_description", "body_html", "json_ld")
    }
    facts = {**landing["content"]["facts"], "price": "free"}
    response = await _edit(client, org, landing, {**content, "facts": facts})
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_content"
    assert (await get_item(client, org, landing["id"]))["version_no"] == 1


async def test_json_ld_keys_that_collide_once_normalised_are_a_400(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    landing = find_item(campaign, "landing")
    # "é" precomposed and "e" + combining accent: one key after NFC normalisation.
    json_ld = {"\u00e9": 1, "e\u0301": 2}
    content = {**landing["content"], "json_ld": json_ld}
    del content["poster_sha256"], content["template_version"], content["facts"]
    del content["locale"]
    response = await _edit(client, org, landing, content)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_content"
    assert (await get_item(client, org, landing["id"]))["version_no"] == 1


@pytest.mark.parametrize(
    "content",
    [
        {},
        {"text": ""},
        {"text": "ok", "poster_sha256": "0" * 64},
        {"text": "ok", "recipients": ["a@example.org"]},
        {"subject": "wrong shape"},
    ],
)
async def test_content_of_the_wrong_shape_is_a_400(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], content: dict[str, Any]
) -> None:
    item = find_item(campaign, "social", "instagram", "mid")
    response = await _edit(client, org, item, content)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_content"
    assert (await get_item(client, org, item["id"]))["version_no"] == 1


async def test_saving_identical_content_creates_no_version(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    item = find_item(campaign, "email")
    response = await _edit(client, org, item, item["content"])
    assert response.status_code == 200
    assert response.json() == item


async def test_an_errored_asset_gets_its_first_version_from_an_edit(
    client: httpx.AsyncClient, org: Org, event: dict[str, Any], promokit: Any
) -> None:
    promokit.asset_errors = {"email": "LLM timed out"}
    campaign = (
        await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    ).json()
    email = find_item(campaign, "email")
    edited = (
        await _edit(client, org, email, {"subject": "Hand-written", "body_html": "<p>Hi</p>"})
    ).json()
    assert edited["asset_status"] == "ok"
    assert edited["asset_error"] is None
    assert edited["version_no"] == 1
    assert edited["status"] == "draft"


async def test_a_published_items_content_cannot_be_changed(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], rt: Runtime
) -> None:
    item = await approve(client, org, find_item(campaign, "social", "x", "announce"))
    await force_published(rt, item["id"])
    response = await _edit(client, org, item, {"text": "Too late"})
    assert response.status_code == 409
    assert response.json() == {
        "error": "not_editable",
        "details": {"item_id": item["id"], "status": "published"},
    }
    after = await get_item(client, org, item["id"])
    assert after["content"] == item["content"]
    assert after["version_no"] == 1


async def test_the_poster_is_not_edited_directly(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    poster = find_item(campaign, "poster")
    response = await _edit(client, org, poster, poster["content"])
    assert response.status_code == 409
    assert response.json()["error"] == "not_editable"
