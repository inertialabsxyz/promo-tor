"""The signed event-change webhook (FR-6, D4; architecture §8.1)."""

import json
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from tests.conftest import SignedPost
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.helpers import (
    Org,
    approve,
    approve_as_accepted_proposal,
    find_item,
    force_published,
    force_scheduled,
    get_item,
)

from promotor import auth
from promotor.db.models import WebhookOutbox
from promotor.runtime import Runtime
from promotor.webhooks import outbound

CHANGES = "/v1/events/evt-1001/changes"


async def _outbox(rt: Runtime) -> list[WebhookOutbox]:
    async with rt.sessionmaker() as session:
        return list(
            (await session.scalars(select(WebhookOutbox).order_by(WebhookOutbox.created_at))).all()
        )


async def _campaign(client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]) -> Any:
    return (await client.get(f"/v1/campaigns/{campaign['id']}", headers=org.headers)).json()


# --- Signature and validation ----------------------------------------------------------------


async def test_a_signed_change_is_accepted(
    signed_post: SignedPost, campaign: dict[str, Any]
) -> None:
    response = await signed_post(CHANGES, {"delivery_id": "d-1", "type": "sold_out"})
    assert response.status_code == 200
    assert response.json() == {
        "status": "accepted",
        "host_event_ref": "evt-1001",
        "event_status": "sold_out",
        "facts_version": 1,
    }


@pytest.mark.parametrize("case", ["unsigned", "wrong_secret", "stale", "tampered", "no_api_key"])
async def test_a_change_without_a_valid_signature_is_a_401_and_changes_nothing(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    clock: FakeClock,
    campaign: dict[str, Any],
    case: str,
) -> None:
    raw = json.dumps({"delivery_id": "d-1", "type": "cancelled"}).encode()
    headers = {
        "Authorization": f"Bearer {org.api_key}",
        "Content-Type": "application/json",
        auth.SIGNATURE_HEADER: auth.sign(org.inbound_secret, raw, clock.now()),
    }
    if case == "unsigned":
        del headers[auth.SIGNATURE_HEADER]
    elif case == "wrong_secret":
        headers[auth.SIGNATURE_HEADER] = auth.sign("whsec_someone_else", raw, clock.now())
    elif case == "stale":
        clock.advance(301)
    elif case == "tampered":
        raw = raw.replace(b"cancelled", b"sold_out ")
    else:
        del headers["Authorization"]

    response = await client.post(CHANGES, content=raw, headers=headers)
    assert response.status_code == 401
    assert response.json()["error"] in {"invalid_signature", "unauthorized"}
    after = await _campaign(client, org, campaign)
    assert after["event_status"] == "active"
    assert after["status"] == "active"


async def test_a_signed_change_is_still_validated(
    signed_post: SignedPost, campaign: dict[str, Any]
) -> None:
    for body in (
        {"delivery_id": "d-1", "type": "postponed"},
        {"delivery_id": "d-1", "type": "updated"},
        {"type": "cancelled"},
        {"delivery_id": "d-1", "type": "cancelled", "attendees": ["a@example.org"]},
    ):
        response = await signed_post(CHANGES, body)
        assert response.status_code == 400, body


async def test_an_updated_event_must_match_the_url(
    signed_post: SignedPost, campaign: dict[str, Any], event: dict[str, Any]
) -> None:
    response = await signed_post(
        CHANGES,
        {"delivery_id": "d-1", "type": "updated", "event": {**event, "host_event_ref": "evt-2"}},
    )
    assert response.status_code == 400


async def test_a_change_for_an_unknown_event_is_a_404(signed_post: SignedPost, org: Org) -> None:
    response = await signed_post(
        "/v1/events/evt-nope/changes", {"delivery_id": "d-1", "type": "cancelled"}
    )
    assert response.status_code == 404
    assert response.json()["error"] == "event_not_found"


async def test_a_repeated_delivery_is_acknowledged_and_ignored(
    signed_post: SignedPost,
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
) -> None:
    body = {"delivery_id": "d-1", "type": "updated", "event": {**event, "price": "€15"}}
    first = await signed_post(CHANGES, body)
    assert (first.json()["status"], first.json()["facts_version"]) == ("accepted", 2)
    second = await signed_post(CHANGES, body)
    assert second.status_code == 200
    assert (second.json()["status"], second.json()["facts_version"]) == ("duplicate", 2)

    # One notification per unpublished item, from the first delivery only.
    assert len(await _outbox(rt)) == len([i for i in campaign["items"] if i["kind"] != "poster"])


# --- updated ---------------------------------------------------------------------------------


async def test_updated_stores_the_new_payload(
    signed_post: SignedPost,
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    event: dict[str, Any],
) -> None:
    new = {**event, "description": "Now with a second set."}
    response = await signed_post(CHANGES, {"delivery_id": "d-1", "type": "updated", "event": new})
    # `description` is not a tracked fact: the payload changes, the facts version does not.
    assert response.json()["facts_version"] == 1
    after = await _campaign(client, org, campaign)
    assert after["event"]["description"] == "Now with a second set."
    assert all(i["status"] == "draft" for i in after["items"])


async def test_a_changed_fact_tells_the_host_which_items_need_reapproval(
    signed_post: SignedPost,
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
) -> None:
    approved = await approve(client, org, find_item(campaign, "email"))
    response = await signed_post(
        CHANGES,
        {"delivery_id": "d-1", "type": "updated", "event": {**event, "venue": "The Great Hall"}},
    )
    assert response.json()["facts_version"] == 2

    after = await get_item(client, org, approved["id"])
    assert after["status"] == "needs_reapproval"
    assert after["approval"]["void_reason"] == "fact_change"

    outbox = await _outbox(rt)
    assert {row.event_type for row in outbox} == {"item.needs_reapproval"}
    email_row = next(row for row in outbox if row.payload["item_id"] == approved["id"])
    assert email_row.payload == {
        "item_id": approved["id"],
        "campaign_id": campaign["id"],
        "host_event_ref": "evt-1001",
        "kind": "email",
        "platform": None,
        "variant": None,
        "status": "needs_reapproval",
        "failure_code": None,
        "published_ref": None,
        "published_url": None,
        "changed_facts": ["venue"],
    }


async def test_an_event_date_change_recomputes_default_slots(
    signed_post: SignedPost, campaign: dict[str, Any], event: dict[str, Any], monkeypatch: Any
) -> None:
    from promotor.scheduler import service as scheduler

    calls: list[Any] = []

    async def recompute(rt: Any, session: Any, event_id: Any) -> None:
        calls.append(event_id)

    monkeypatch.setattr(scheduler, "recompute_default_slots", recompute)
    await signed_post(
        CHANGES,
        {"delivery_id": "d-1", "type": "updated", "event": {**event, "venue": "Elsewhere"}},
    )
    assert calls == []
    await signed_post(
        CHANGES,
        {
            "delivery_id": "d-2",
            "type": "updated",
            "event": {**event, "venue": "Elsewhere", "eventDate": "2026-12-08T19:30:00+01:00"},
        },
    )
    assert len(calls) == 1


# --- cancelled -------------------------------------------------------------------------------


async def test_cancelled_cancels_the_event_the_campaign_and_every_unpublished_item(
    signed_post: SignedPost,
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    monkeypatch: Any,
) -> None:
    from promotor.hosting import expiry

    replaced: list[Any] = []

    async def replace(rt: Any, session: Any, campaign_id: Any) -> None:
        replaced.append(str(campaign_id))

    monkeypatch.setattr(expiry, "replace_with_cancelled", replace)

    published = await approve(client, org, find_item(campaign, "landing"))
    await force_published(rt, published["id"])
    approved = await approve(client, org, find_item(campaign, "email"))
    scheduled = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    await force_scheduled(rt, scheduled["id"])

    response = await signed_post(CHANGES, {"delivery_id": "d-1", "type": "cancelled"})
    assert response.json()["event_status"] == "cancelled"

    after = await _campaign(client, org, campaign)
    assert after["status"] == "cancelled"
    assert after["event_status"] == "cancelled"
    statuses = {i["id"]: i["status"] for i in after["items"]}
    # Already-published items are never changed automatically; the poster row stays draft.
    assert statuses.pop(published["id"]) == "published"
    assert statuses.pop(find_item(campaign, "poster")["id"]) == "draft"
    assert set(statuses.values()) == {"cancelled"}
    assert (await get_item(client, org, approved["id"]))["approval"]["valid"] is False

    # The published landing page is replaced with a "cancelled" page (hook, A.3)...
    assert replaced == [campaign["id"]]
    # ...and the host is told which published items are affected.
    [row] = await _outbox(rt)
    assert row.event_type == "published_items.affected"
    assert row.payload["change"] == "cancelled"
    assert [i["item_id"] for i in row.payload["items"]] == [published["id"]]
    assert row.payload["items"][0]["published_url"] == "https://x.test/post-1"


async def test_nothing_can_be_edited_approved_or_created_after_cancellation(
    signed_post: SignedPost,
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    event: dict[str, Any],
) -> None:
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "cancelled"})
    item = find_item(campaign, "social", "x", "announce")
    edit = await client.put(
        f"/v1/items/{item['id']}/content", json={"content": {"text": "x"}}, headers=org.headers
    )
    assert edit.status_code == 409
    approval = await client.post(
        f"/v1/items/{item['id']}/approve",
        json={"content_hash": item["content_hash"], "facts_version": item["facts_version"]},
        headers=org.headers,
    )
    assert approval.status_code == 409
    regenerate = await client.post(
        f"/v1/campaigns/{campaign['id']}/assets/email/regenerate", headers=org.headers
    )
    assert regenerate.status_code == 409
    again = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    assert (again.status_code, again.json()["error"]) == (409, "event_cancelled")


# --- sold_out --------------------------------------------------------------------------------


async def test_sold_out_pauses_approved_and_scheduled_items_and_triggers_the_agent(
    signed_post: SignedPost,
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    monkeypatch: Any,
) -> None:
    from promotor.agent import triggers

    triggered: list[tuple[str, str]] = []

    async def enqueue(
        rt: Any, session: Any, campaign_id: Any, trigger: Any, not_before: Any
    ) -> None:
        triggered.append((str(campaign_id), trigger.value))

    monkeypatch.setattr(triggers, "enqueue", enqueue)

    approved = await approve(client, org, find_item(campaign, "email"))
    scheduled = await approve(client, org, find_item(campaign, "social", "x", "lastcall"))
    await force_scheduled(rt, scheduled["id"])
    draft = find_item(campaign, "social", "x", "mid")

    response = await signed_post(CHANGES, {"delivery_id": "d-1", "type": "sold_out"})
    assert response.json()["event_status"] == "sold_out"

    paused_email = await get_item(client, org, approved["id"])
    assert (paused_email["status"], paused_email["paused_from"]) == ("paused", "approved")
    # A paused item holds its approval (FR-5).
    assert paused_email["approval"]["valid"] is True
    paused_post = await get_item(client, org, scheduled["id"])
    assert (paused_post["status"], paused_post["paused_from"]) == ("paused", "scheduled")
    assert (await get_item(client, org, draft["id"]))["status"] == "draft"

    [row] = await _outbox(rt)
    assert row.event_type == "items.paused"
    assert row.payload["reason"] == "sold_out"
    assert set(row.payload["item_ids"]) == {approved["id"], scheduled["id"]}
    assert triggered == [(campaign["id"], "sold_out")]


async def test_a_second_sold_out_notification_pauses_nothing_more(
    signed_post: SignedPost,
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    rt: Runtime,
) -> None:
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "sold_out"})
    # Approved after the sell-out, through an accepted proposal — as the sold-out replacement
    # will be (FR-19).
    replacement = find_item(campaign, "social", "x", "announce")
    await approve_as_accepted_proposal(rt, replacement)
    await signed_post(CHANGES, {"delivery_id": "d-2", "type": "sold_out"})
    assert (await get_item(client, org, replacement["id"]))["status"] == "scheduled"


async def test_a_fact_change_voids_a_paused_items_approval(
    signed_post: SignedPost,
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    event: dict[str, Any],
) -> None:
    approved = await approve(client, org, find_item(campaign, "email"))
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "sold_out"})
    await signed_post(
        CHANGES, {"delivery_id": "d-2", "type": "updated", "event": {**event, "price": "€20"}}
    )
    after = await get_item(client, org, approved["id"])
    assert (after["status"], after["paused_from"]) == ("needs_reapproval", None)
    assert after["approval"]["valid"] is False


# --- delivery --------------------------------------------------------------------------------


async def test_an_event_change_reaches_the_host(
    client: httpx.AsyncClient,
    rt: Runtime,
    org: Org,
    host: FakeHost,
    campaign: dict[str, Any],
    signed_post: SignedPost,
    event: dict[str, Any],
) -> None:
    await signed_post(
        "/v1/events/evt-1001/changes",
        {"delivery_id": "d-1", "type": "updated", "event": {**event, "price": "€15"}},
    )
    await outbound.deliver_due(rt, rt.clock.now())
    notifications = host.of_type("item.needs_reapproval")
    assert len(notifications) == 8
    assert all(delivery.signature_valid for delivery in host.deliveries)
    # Payloads carry IDs, statuses and URLs only — never content.
    for notification in notifications:
        assert set(notification["data"]) == {
            "item_id",
            "campaign_id",
            "host_event_ref",
            "kind",
            "platform",
            "variant",
            "status",
            "failure_code",
            "published_ref",
            "published_url",
            "changed_facts",
        }
