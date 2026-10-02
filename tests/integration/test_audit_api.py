"""The audit trail (FR-14; architecture §7)."""

from typing import Any

import httpx
from tests.conftest import SignedPost
from tests.fakes.clock import FakeClock
from tests.helpers import Org, approve, find_item, make_org

from promotor.runtime import Runtime


async def _audit(client: httpx.AsyncClient, org: Org, **params: Any) -> list[dict[str, Any]]:
    response = await client.get("/v1/audit", params=params, headers=org.headers)
    assert response.status_code == 200, response.text
    entries: list[dict[str, Any]] = response.json()["entries"]
    return entries


async def test_campaign_creation_approval_and_edits_are_recorded_with_who_and_when(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], clock: FakeClock
) -> None:
    item = find_item(campaign, "email")
    clock.advance(60)
    await approve(client, org, item)
    clock.advance(60)
    await client.put(
        f"/v1/items/{item['id']}/content",
        json={"content": {"subject": "New", "body_html": "<p>New</p>"}},
        headers={**org.headers, "X-Actor": "staff-7"},
    )

    entries = await _audit(client, org)
    # Newest first.
    assert [(e["action"], e["actor_type"], e["actor_ref"], e["at"]) for e in entries] == [
        ("item.content_changed", "staff", "staff-7", "2026-10-02T09:02:00Z"),
        ("item.approved", "staff", "staff-42", "2026-10-02T09:01:00Z"),
        ("campaign.created", "staff", "staff-42", "2026-10-02T09:00:00Z"),
    ]
    approved = entries[1]
    assert approved["item_id"] == item["id"]
    assert approved["campaign_id"] == campaign["id"]
    assert approved["detail"] == {
        "version_id": item["current_version_id"],
        "content_hash": item["content_hash"],
        "facts_version": 1,
    }
    assert entries[0]["detail"]["source"] == "edited"


async def test_host_changes_and_cancellations_are_recorded(
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    signed_post: SignedPost,
    event: dict[str, Any],
) -> None:
    approved = await approve(client, org, find_item(campaign, "email"))
    await signed_post(
        "/v1/events/evt-1001/changes",
        {"delivery_id": "d-1", "type": "updated", "event": {**event, "price": "€15"}},
    )
    await signed_post("/v1/events/evt-1001/changes", {"delivery_id": "d-2", "type": "cancelled"})

    [updated] = await _audit(client, org, action="event.updated")
    assert updated["actor_type"] == "host"
    assert updated["detail"] == {
        "host_event_ref": "evt-1001",
        "changed_facts": ["price"],
        "facts_version": 2,
    }
    voided = await _audit(client, org, action="item.needs_reapproval", item_id=approved["id"])
    assert len(voided) == 1
    assert len(await _audit(client, org, action="event.cancelled")) == 1
    cancelled = await _audit(client, org, action="item.cancelled")
    assert len(cancelled) == 8
    assert all(e["detail"] == {"reason": "event_cancelled"} for e in cancelled)


async def test_the_trail_can_be_filtered_and_paged(
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    clock: FakeClock,
    signed_post: SignedPost,
) -> None:
    item = find_item(campaign, "landing")
    clock.advance(600)
    await approve(client, org, item)
    await signed_post("/v1/events/evt-1001/changes", {"delivery_id": "d-1", "type": "sold_out"})

    assert {e["action"] for e in await _audit(client, org, item_id=item["id"])} == {
        "item.approved",
        "item.paused",
    }
    assert {e["action"] for e in await _audit(client, org, actor_type="host")} == {
        "event.sold_out",
        "item.paused",
    }
    assert len(await _audit(client, org, campaign_id=campaign["id"])) == 3
    assert [e["action"] for e in await _audit(client, org, until="2026-10-02T09:05:00Z")] == [
        "campaign.created"
    ]
    assert len(await _audit(client, org, since="2026-10-02T09:05:00+00:00")) == 3
    everything = await _audit(client, org)
    assert await _audit(client, org, limit=2, offset=1) == everything[1:3]


async def test_bad_audit_filters_are_a_400(client: httpx.AsyncClient, org: Org) -> None:
    for params in (
        {"limit": 0},
        {"limit": 501},
        {"since": "2026-10-02T09:05:00"},
        {"campaign_id": "not-a-uuid"},
        {"actor_type": "robot"},
    ):
        response = await client.get("/v1/audit", params=params, headers=org.headers)
        assert response.status_code == 400, params


async def test_the_trail_is_scoped_to_the_organisation(
    client: httpx.AsyncClient, rt: Runtime, org: Org, campaign: dict[str, Any]
) -> None:
    other = await make_org(rt, "Another centre")
    assert await _audit(client, other) == []
    assert await _audit(client, other, campaign_id=campaign["id"]) == []
