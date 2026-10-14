"""Campaign creation, listing and reading (FR-1; architecture §7, §9)."""

from typing import Any

import httpx
from sqlalchemy import func, select
from tests.fakes.promokit import FakePromoKit
from tests.helpers import Org, approve, find_item, get_item, make_org

from promotor import hashing
from promotor.db.models import Blob, Campaign, CampaignItem, ContentVersion, Event
from promotor.runtime import Runtime


async def _count(rt: Runtime, model: Any) -> int:
    async with rt.sessionmaker() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def test_create_campaign_stores_the_promo_kit_as_draft_items(
    campaign: dict[str, Any], promokit: FakePromoKit, event: dict[str, Any]
) -> None:
    assert campaign["status"] == "active"
    assert campaign["host_event_ref"] == "evt-1001"
    assert campaign["event"]["title"] == event["title"]
    assert campaign["event_status"] == "active"
    assert campaign["facts_version"] == 1
    assert campaign["email_list_id"] == "aud_123"
    assert campaign["created_by"] == "staff-42"

    kinds = [(i["kind"], i["platform"], i["variant"]) for i in campaign["items"]]
    assert kinds == [
        ("poster", None, None),
        ("landing", None, None),
        ("email", None, None),
        ("social", "instagram", "announce"),
        ("social", "x", "announce"),
        ("social", "instagram", "mid"),
        ("social", "x", "mid"),
        ("social", "instagram", "lastcall"),
        ("social", "x", "lastcall"),
    ]
    for item in campaign["items"]:
        assert item["status"] == "draft"
        assert item["asset_status"] == "ok"
        assert item["origin"] == "kit"
        assert item["version_no"] == 1
        assert item["approval"] is None
        assert item["depends_on"] == ["title", "eventDate", "venue", "price", "ticketUrl"]
        assert item["content_hash"] == hashing.content_hash(item["content"])

    # promo-kit was asked once, for the enabled platforms, with its own event fields only.
    [(path, body)] = promokit.requests
    assert path == "/promokit"
    assert "host_event_ref" not in body["event"]
    assert body["event"]["eventDate"] == "2026-12-01T19:30:00+01:00"
    assert body["options"]["platforms"] == ["instagram", "x"]


async def test_item_content_has_the_shape_for_its_kind(
    campaign: dict[str, Any], promokit: FakePromoKit
) -> None:
    poster_sha = hashing.sha256_hex(promokit.poster_png(1))
    assert find_item(campaign, "poster")["content"] == {
        "sha256": poster_sha,
        "content_type": "image/png",
        "template_id": "default",
    }
    assert find_item(campaign, "social", "x", "announce")["content"] == {
        "text": "announce post for x (v1)"
    }
    assert find_item(campaign, "social", "instagram", "mid")["content"] == {
        "text": "mid post for instagram (v1)",
        "poster_sha256": poster_sha,
    }
    assert set(find_item(campaign, "email")["content"]) == {"subject", "body_html"}
    landing = find_item(campaign, "landing")["content"]
    assert set(landing) == {
        "meta_title",
        "meta_description",
        "body_html",
        "json_ld",
        "poster_sha256",
        "template_version",
        "facts",
        "locale",
    }
    assert landing["poster_sha256"] == poster_sha
    assert landing["template_version"] == "3"
    # The language of the organisation, so the hash covers the page's fixed text (FR-8).
    assert landing["locale"] == "en"
    # The facts that the page shows are copied from the event, so the hash covers them (D2).
    assert landing["facts"] == {
        "event_date": "2026-12-01T19:30:00+01:00",
        "venue": "The Courtyard",
        "price": "€12",
        "ticket_url": "https://host.test/tickets/evt-1001",
    }


async def test_poster_bytes_are_stored_by_hash(
    rt: Runtime, campaign: dict[str, Any], promokit: FakePromoKit
) -> None:
    async with rt.sessionmaker() as session:
        [blob] = (await session.scalars(select(Blob))).all()
    assert blob.data == promokit.poster_png(1)
    assert blob.sha256 == hashing.sha256_hex(blob.data)
    assert blob.content_type == "image/png"


async def test_poster_is_downloaded_when_promokit_returns_an_http_url(
    client: httpx.AsyncClient, org: Org, event: dict[str, Any], promokit: FakePromoKit, rt: Runtime
) -> None:
    promokit.poster_over_http = True
    response = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    assert response.status_code == 201
    poster = find_item(response.json(), "poster")
    assert poster["content"]["sha256"] == hashing.sha256_hex(promokit.poster_png(1))
    assert await _count(rt, Blob) == 1


async def test_per_asset_errors_are_preserved_and_the_campaign_is_still_created(
    client: httpx.AsyncClient, org: Org, event: dict[str, Any], promokit: FakePromoKit
) -> None:
    promokit.asset_errors = {"email": "LLM timed out", "social": "LLM timed out"}
    response = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    assert response.status_code == 201
    campaign = response.json()

    email = find_item(campaign, "email")
    assert email["asset_status"] == "error"
    assert email["asset_error"] == "LLM timed out"
    # An errored asset has no content version until it is regenerated or edited.
    assert email["content"] is None and email["content_hash"] is None
    assert email["current_version_id"] is None

    social = [i for i in campaign["items"] if i["kind"] == "social"]
    assert len(social) == 6
    assert all(i["asset_status"] == "error" and i["content"] is None for i in social)
    assert find_item(campaign, "landing")["asset_status"] == "ok"
    assert find_item(campaign, "poster")["asset_status"] == "ok"


async def test_failed_poster_leaves_dependents_without_a_poster_hash(
    client: httpx.AsyncClient, org: Org, event: dict[str, Any], promokit: FakePromoKit
) -> None:
    promokit.poster_over_http = True
    promokit.poster_download_fails = True
    response = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    assert response.status_code == 201
    campaign = response.json()
    poster = find_item(campaign, "poster")
    assert poster["asset_status"] == "error"
    assert "500" in poster["asset_error"]
    assert find_item(campaign, "landing")["content"]["poster_sha256"] is None
    assert (
        find_item(campaign, "social", "instagram", "announce")["content"]["poster_sha256"] is None
    )


async def test_unreachable_promokit_is_a_502_and_nothing_is_stored(
    client: httpx.AsyncClient, org: Org, event: dict[str, Any], promokit: FakePromoKit, rt: Runtime
) -> None:
    promokit.unreachable = True
    response = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    assert response.status_code == 502
    assert response.json()["error"] == "promokit_unavailable"
    for model in (Event, Campaign, CampaignItem, ContentVersion, Blob):
        assert await _count(rt, model) == 0


async def test_promokit_error_status_is_a_502(
    client: httpx.AsyncClient, org: Org, event: dict[str, Any], promokit: FakePromoKit, rt: Runtime
) -> None:
    promokit.status_code = 500
    response = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    assert response.status_code == 502
    assert await _count(rt, Campaign) == 0


async def test_event_rejected_by_promokit_is_a_400(
    client: httpx.AsyncClient, org: Org, event: dict[str, Any], promokit: FakePromoKit, rt: Runtime
) -> None:
    promokit.reject_with = {"error": "validation_error", "details": [{"loc": ["event", "title"]}]}
    response = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    assert response.status_code == 400
    assert response.json()["error"] == "promokit_rejected"
    assert await _count(rt, Campaign) == 0


async def test_only_enabled_channels_get_items(
    client: httpx.AsyncClient, org: Org, event: dict[str, Any], promokit: FakePromoKit, rt: Runtime
) -> None:
    rt.settings.enabled_channels = ["landing", "x"]  # type: ignore[list-item]
    response = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    assert response.status_code == 201
    kinds = {(i["kind"], i["platform"]) for i in response.json()["items"]}
    assert kinds == {("poster", None), ("landing", None), ("social", "x")}
    assert promokit.requests[0][1]["options"]["platforms"] == ["x"]


async def test_fake_only_creates_items_as_if_all_channels_were_enabled(
    client: httpx.AsyncClient, org: Org, event: dict[str, Any], rt: Runtime
) -> None:
    rt.settings.enabled_channels = ["fake"]  # type: ignore[list-item]
    response = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    assert response.status_code == 201
    assert len(response.json()["items"]) == 9


async def test_campaign_can_be_created_without_an_actor_or_optional_fields(
    client: httpx.AsyncClient, org: Org
) -> None:
    response = await client.post(
        "/v1/campaigns",
        json={"event": {"host_event_ref": "evt-2", "title": "T", "description": "D"}},
        headers={"Authorization": f"Bearer {org.api_key}"},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["created_by"] is None
    assert body["event"]["eventDate"] is None


async def test_naive_event_date_is_a_400(
    client: httpx.AsyncClient, org: Org, event: dict[str, Any], promokit: FakePromoKit
) -> None:
    event["eventDate"] = "2026-12-01T19:30:00"
    response = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    assert response.status_code == 400
    assert response.json()["error"] == "validation_error"
    assert promokit.requests == []


async def test_missing_event_reference_is_a_400(
    client: httpx.AsyncClient, org: Org, event: dict[str, Any]
) -> None:
    del event["host_event_ref"]
    response = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    assert response.status_code == 400
    assert response.json()["details"][0]["loc"] == ["body", "event", "host_event_ref"]


async def test_get_campaign_returns_it_with_items(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    response = await client.get(f"/v1/campaigns/{campaign['id']}", headers=org.headers)
    assert response.status_code == 200
    assert response.json() == campaign


async def test_list_campaigns_filters_by_host_event_ref(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], event: dict[str, Any]
) -> None:
    other = {**event, "host_event_ref": "evt-2002", "title": "Other"}
    assert (
        await client.post("/v1/campaigns", json={"event": other}, headers=org.headers)
    ).status_code == 201

    everything = (await client.get("/v1/campaigns", headers=org.headers)).json()["campaigns"]
    assert {c["host_event_ref"] for c in everything} == {"evt-1001", "evt-2002"}
    assert "items" not in everything[0]

    filtered = await client.get(
        "/v1/campaigns", params={"host_event_ref": "evt-1001"}, headers=org.headers
    )
    assert [c["id"] for c in filtered.json()["campaigns"]] == [campaign["id"]]


async def test_campaigns_are_scoped_to_the_organisation(
    client: httpx.AsyncClient, rt: Runtime, campaign: dict[str, Any]
) -> None:
    other = await make_org(rt, "Another centre")
    response = await client.get(f"/v1/campaigns/{campaign['id']}", headers=other.headers)
    assert response.status_code == 404
    assert response.json() == {
        "error": "campaign_not_found",
        "details": {"campaign_id": campaign["id"]},
    }
    assert (await client.get("/v1/campaigns", headers=other.headers)).json() == {"campaigns": []}
    item_id = campaign["items"][0]["id"]
    assert (await client.get(f"/v1/items/{item_id}", headers=other.headers)).status_code == 404


async def test_second_campaign_for_an_event_reuses_the_event(
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    event: dict[str, Any],
    rt: Runtime,
) -> None:
    response = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    assert response.status_code == 201
    assert response.json()["id"] != campaign["id"]
    assert response.json()["facts_version"] == 1
    assert await _count(rt, Event) == 1


async def test_new_campaign_with_changed_facts_voids_the_older_campaigns_approvals(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], event: dict[str, Any]
) -> None:
    x_post = await approve(client, org, find_item(campaign, "social", "x", "announce"))
    assert x_post["status"] == "scheduled"

    changed = {**event, "venue": "The Great Hall"}
    response = await client.post("/v1/campaigns", json={"event": changed}, headers=org.headers)
    assert response.status_code == 201
    assert response.json()["facts_version"] == 2

    stale = await get_item(client, org, x_post["id"])
    assert stale["status"] == "needs_reapproval"
    assert stale["approval"]["valid"] is False
