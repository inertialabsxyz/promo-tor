"""EV-4 — Fact changes void approval.

An event-change notification voids the approvals of dependent unpublished items (FR-6, D4). The
tracked facts are title, eventDate, venue, price and ticketUrl; published items are never
changed.
"""

import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import update
from tests.conftest import SignedPost
from tests.fakes.host import FakeHost
from tests.helpers import Org, approve, find_item, force_published, force_scheduled, get_item

from promotor.approvals import service as approvals
from promotor.db.models import CampaignItem
from promotor.db.session import session_scope
from promotor.events.service import changed_facts
from promotor.runtime import Runtime

CHANGES = "/v1/events/evt-1001/changes"
FACT_CHANGES = [
    ("title", "Midsummer Jazz Night — Second Date"),
    ("eventDate", "2026-12-08T19:30:00+01:00"),
    ("venue", "The Great Hall"),
    ("price", "€15"),
    ("ticketUrl", "https://host.test/tickets/second-date"),
]
# The tracked facts that a landing page shows, by their name in its content (architecture §5).
LANDING_FACTS = {
    "eventDate": "event_date",
    "venue": "venue",
    "price": "price",
    "ticketUrl": "ticket_url",
}


async def _has_valid_approval(rt: Runtime, item_id: str) -> bool:
    """What the publish pipeline will ask before sending an item (architecture §10.2)."""
    async with rt.sessionmaker() as session:
        item = await session.get_one(CampaignItem, uuid.UUID(item_id))
        return await approvals.valid_approval(session, item) is not None


async def _approve_everything(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> list[dict[str, Any]]:
    return [
        await approve(client, org, item) for item in campaign["items"] if item["kind"] != "poster"
    ]


@pytest.mark.parametrize(("fact", "value"), FACT_CHANGES)
async def test_a_change_to_any_tracked_fact_voids_every_dependent_approval(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: SignedPost,
    fact: str,
    value: str,
) -> None:
    approved = await _approve_everything(client, org, campaign)
    assert len(approved) == 8

    response = await signed_post(
        CHANGES, {"delivery_id": "d-1", "type": "updated", "event": {**event, fact: value}}
    )
    assert response.status_code == 200
    assert response.json()["facts_version"] == 2

    for item in approved:
        after = await get_item(client, org, item["id"])
        assert after["status"] == "needs_reapproval", (fact, after["kind"])
        assert after["approval"]["valid"] is False
        assert after["approval"]["void_reason"] == "fact_change"
        assert not await _has_valid_approval(rt, item["id"])
        if after["kind"] == "landing" and fact in LANDING_FACTS:
            # The page shows this fact, so its content has the new value (architecture §8.1).
            assert after["content"]["facts"][LANDING_FACTS[fact]] == value
            assert after["version_no"] == item["version_no"] + 1
            continue
        # The content itself is untouched: it is the approval that no longer holds.
        assert after["content_hash"] == item["content_hash"]


async def test_a_landing_page_gets_the_new_facts_as_a_derived_version(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    landing = await approve(client, org, find_item(campaign, "landing"))
    changed = {**event, "venue": "The Great Hall", "price": "€15"}
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "updated", "event": changed})

    after = await get_item(client, org, landing["id"])
    assert after["status"] == "needs_reapproval"
    assert after["content"] == {
        **landing["content"],
        "facts": {**landing["content"]["facts"], "venue": "The Great Hall", "price": "€15"},
    }
    versions = (await client.get(f"/v1/items/{landing['id']}/versions", headers=org.headers)).json()
    assert [version["source"] for version in versions["versions"]] == ["generated", "derived"]
    # The approval of the old facts does not hold for the new content (EV-2).
    assert after["approval"]["content_hash"] == landing["content_hash"] != after["content_hash"]
    assert not await _has_valid_approval(rt, landing["id"])

    # Staff approve what they now see, and that is what has the new facts.
    again = await approve(client, org, after)
    assert again["approval"]["content_hash"] == after["content_hash"]


async def test_a_removed_ticket_address_leaves_the_landing_page(
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    landing = find_item(campaign, "landing")
    without = {k: v for k, v in event.items() if k != "ticketUrl"}
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "updated", "event": without})
    after = await get_item(client, org, landing["id"])
    assert after["status"] == "needs_reapproval"
    assert after["content"]["facts"]["ticket_url"] is None


async def test_a_title_change_makes_no_new_landing_version(
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    # The page does not take the title from the facts: promo-kit writes it into the body.
    landing = find_item(campaign, "landing")
    await signed_post(
        CHANGES, {"delivery_id": "d-1", "type": "updated", "event": {**event, "title": "New"}}
    )
    after = await get_item(client, org, landing["id"])
    assert (after["status"], after["version_no"]) == ("needs_reapproval", landing["version_no"])


async def test_a_published_landing_page_keeps_its_facts(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    landing = await approve(client, org, find_item(campaign, "landing"))
    await force_published(rt, landing["id"])
    await signed_post(
        CHANGES, {"delivery_id": "d-1", "type": "updated", "event": {**event, "price": "€15"}}
    )
    after = await get_item(client, org, landing["id"])
    assert (after["status"], after["content_hash"]) == ("published", landing["content_hash"])


async def test_removing_a_tracked_fact_is_a_change(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    approved = await approve(client, org, find_item(campaign, "email"))
    without_price = {k: v for k, v in event.items() if k != "price"}
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "updated", "event": without_price})
    assert (await get_item(client, org, approved["id"]))["status"] == "needs_reapproval"
    assert not await _has_valid_approval(rt, approved["id"])


async def test_the_same_instant_at_a_different_offset_is_a_change(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    # 19:30+01:00 and 18:30Z are the same moment, but the local time staff approved has changed.
    approved = await approve(client, org, find_item(campaign, "email"))
    moved = {**event, "eventDate": "2026-12-01T18:30:00+00:00"}
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "updated", "event": moved})
    assert not await _has_valid_approval(rt, approved["id"])


@pytest.mark.parametrize(
    "untracked",
    [{"description": "Rewritten"}, {"category": "theatre"}, {"imageUrl": "https://host.test/b"}],
)
async def test_a_change_to_an_untracked_field_voids_nothing(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: SignedPost,
    untracked: dict[str, str],
) -> None:
    approved = await approve(client, org, find_item(campaign, "email"))
    response = await signed_post(
        CHANGES, {"delivery_id": "d-1", "type": "updated", "event": {**event, **untracked}}
    )
    assert response.json()["facts_version"] == 1
    after = await get_item(client, org, approved["id"])
    assert after["status"] == "approved"
    assert await _has_valid_approval(rt, approved["id"])


async def test_an_identical_update_voids_nothing(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    approved = await approve(client, org, find_item(campaign, "email"))
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "updated", "event": event})
    assert await _has_valid_approval(rt, approved["id"])


async def test_only_items_that_depend_on_the_changed_fact_are_voided(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    independent = await approve(client, org, find_item(campaign, "social", "x", "announce"))
    dependent = await approve(client, org, find_item(campaign, "email"))
    async with session_scope(rt.sessionmaker) as session:
        await session.execute(
            update(CampaignItem)
            .where(CampaignItem.id == uuid.UUID(independent["id"]))
            .values(depends_on=["title", "venue"])
        )

    await signed_post(
        CHANGES, {"delivery_id": "d-1", "type": "updated", "event": {**event, "price": "€15"}}
    )
    assert (await get_item(client, org, independent["id"]))["status"] == "scheduled"
    assert await _has_valid_approval(rt, independent["id"])
    assert (await get_item(client, org, dependent["id"]))["status"] == "needs_reapproval"
    assert not await _has_valid_approval(rt, dependent["id"])


async def test_scheduled_paused_and_draft_items_all_need_reapproval(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    scheduled = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    await force_scheduled(rt, scheduled["id"])
    draft = find_item(campaign, "landing")

    await signed_post(
        CHANGES, {"delivery_id": "d-1", "type": "updated", "event": {**event, "venue": "Hall"}}
    )
    for item_id in (scheduled["id"], draft["id"]):
        assert (await get_item(client, org, item_id))["status"] == "needs_reapproval"
    assert not await _has_valid_approval(rt, scheduled["id"])
    # The poster asset row is never approved or published; its status stays draft.
    assert (await get_item(client, org, find_item(campaign, "poster")["id"]))["status"] == "draft"


async def test_published_items_are_never_changed_and_the_host_is_told(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    host: FakeHost,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    from promotor.webhooks import outbound

    published = await approve(client, org, find_item(campaign, "social", "x", "announce"))
    await force_published(rt, published["id"])
    before = await get_item(client, org, published["id"])

    await signed_post(
        CHANGES, {"delivery_id": "d-1", "type": "updated", "event": {**event, "price": "€15"}}
    )
    after = await get_item(client, org, published["id"])
    # Nothing about the item changed; only the event's facts version it is shown alongside.
    assert after == {**before, "facts_version": 2}
    assert after["status"] == "published"

    await outbound.deliver_due(rt, rt.clock.now())
    [affected] = host.of_type("published_items.affected")
    assert affected["data"]["change"] == "updated"
    assert affected["data"]["changed_facts"] == ["price"]
    assert [item["item_id"] for item in affected["data"]["items"]] == [published["id"]]
    # Unpublished items are reported separately, one notification each.
    assert len(host.of_type("item.needs_reapproval")) == 7


async def test_a_voided_item_can_be_reapproved_against_the_new_facts(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    approved = await approve(client, org, find_item(campaign, "email"))
    await signed_post(
        CHANGES, {"delivery_id": "d-1", "type": "updated", "event": {**event, "price": "€15"}}
    )
    stale = await get_item(client, org, approved["id"])
    again = await approve(client, org, stale)
    assert again["status"] == "approved"
    assert again["approval"]["valid"] is True
    assert again["approval"]["id"] != approved["approval"]["id"]
    assert await _has_valid_approval(rt, approved["id"])


async def test_an_approval_given_against_the_old_facts_is_refused(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    # A fact change must not be undone by an approver whose screen predates it: the content is
    # unchanged, so only the facts version tells the two apart.
    for seen in (
        await approve(client, org, find_item(campaign, "email")),
        find_item(campaign, "social", "x", "announce"),
    ):
        assert seen["facts_version"] == 1
    await signed_post(
        CHANGES, {"delivery_id": "d-1", "type": "updated", "event": {**event, "venue": "Hall"}}
    )
    for kind, platform, variant in (("email", None, None), ("social", "x", "announce")):
        seen = find_item(campaign, kind, platform, variant)
        response = await client.post(
            f"/v1/items/{seen['id']}/approve",
            json={"content_hash": seen["content_hash"], "facts_version": 1},
            headers=org.headers,
        )
        assert response.status_code == 409
        assert response.json()["error"] == "facts_changed"
        assert (await get_item(client, org, seen["id"]))["status"] == "needs_reapproval"
        assert not await _has_valid_approval(rt, seen["id"])


async def test_a_cancellation_voids_every_pending_approval(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    approved = await _approve_everything(client, org, campaign)
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "cancelled"})
    for item in approved:
        after = await get_item(client, org, item["id"])
        assert after["status"] == "cancelled"
        assert after["approval"]["void_reason"] == "event_cancelled"
        assert not await _has_valid_approval(rt, item["id"])


async def test_an_unsigned_change_voids_nothing(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
) -> None:
    approved = await approve(client, org, find_item(campaign, "email"))
    response = await client.post(
        CHANGES,
        json={"delivery_id": "d-1", "type": "updated", "event": {**event, "price": "€15"}},
        headers=org.headers,
    )
    assert response.status_code == 401
    assert await _has_valid_approval(rt, approved["id"])


def test_changed_facts_compares_only_the_tracked_facts() -> None:
    old = {"title": "A", "eventDate": "2026-12-01T19:30:00+01:00", "venue": "V", "price": "€1"}
    assert changed_facts(old, dict(old)) == []
    assert changed_facts(old, {**old, "description": "new", "category": "x"}) == []
    assert changed_facts(old, {**old, "title": "B", "price": None}) == ["title", "price"]
    assert changed_facts({}, old) == ["title", "eventDate", "venue", "price"]
    assert changed_facts(old, {**old, "ticketUrl": "https://host.test/t"}) == ["ticketUrl"]


async def test_a_page_that_got_its_facts_later_depends_on_each_fact_that_it_shows(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    host: FakeHost,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    from promotor.webhooks import outbound

    # An item made before `ticketUrl` was a tracked fact depends on the first four (§5).
    landing = find_item(campaign, "landing")
    async with session_scope(rt.sessionmaker) as session:
        await session.execute(
            update(CampaignItem)
            .where(CampaignItem.id == uuid.UUID(landing["id"]))
            .values(depends_on=["title", "eventDate", "venue", "price"])
        )
    # A regeneration gives it template version 2, and thus a page with the ticket link.
    response = await client.post(
        f"/v1/campaigns/{campaign['id']}/assets/landing/regenerate", headers=org.headers
    )
    assert response.status_code == 200
    regenerated = find_item(response.json(), "landing")
    assert regenerated["depends_on"] == ["title", "eventDate", "venue", "price", "ticketUrl"]
    approved = await approve(client, org, regenerated)

    new_address = "https://host.test/tickets/second-date"
    await signed_post(
        CHANGES,
        {"delivery_id": "d-1", "type": "updated", "event": {**event, "ticketUrl": new_address}},
    )
    after = await get_item(client, org, approved["id"])
    assert after["status"] == "needs_reapproval"
    assert after["content"]["facts"]["ticket_url"] == new_address
    assert after["approval"]["void_reason"] == "fact_change"
    assert not await _has_valid_approval(rt, approved["id"])
    await outbound.deliver_due(rt, rt.clock.now())
    assert approved["id"] in [
        told["data"]["item_id"] for told in host.of_type("item.needs_reapproval")
    ]
