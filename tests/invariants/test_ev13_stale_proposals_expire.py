"""EV-13 — Stale proposals expire.

A proposal whose slot has passed, whose base content or schedule changed, whose event facts
changed, or whose event was cancelled or sold out cannot be accepted — so no proposal can publish
after cancellation (EV-5) (FR-17, D4, FR-6, FR-12).

Each test makes one proposal stale by one cause from architecture §14.4, then checks three
things: accepting it is a `409` that changes nothing, `expire_stale` marks it `expired` with that
cause and tells the host, and nothing is published.
"""

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from tests.agenting import (
    CHANGES,
    accept,
    agent_on,
    get_proposal,
    list_proposals,
    propose,
    propose_new_post,
    snapshot,
)
from tests.conftest import SignedPost
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.helpers import Org, approve, find_item, get_item
from tests.scheduling import approve_and_publish_now, fake_channel, post, set_slot, tick

from promotor.config import Settings
from promotor.proposals import service as proposals
from promotor.runtime import Runtime
from promotor.schemas.enums import ProposalKind
from promotor.webhooks import outbound

SLOT_IN = timedelta(hours=6)

Cause = Callable[[], Awaitable[Any]]


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return agent_on(settings)


def _accept_body(proposal: dict[str, Any]) -> dict[str, Any]:
    content_hash = proposal["proposed_content_hash"]
    return {"content_hash": content_hash} if content_hash else {}


async def _assert_stale(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    host: FakeHost,
    *stale: tuple[dict[str, Any], str],
) -> None:
    """Accepting each proposal is refused and changes nothing; the periodic task then expires
    each one with its cause."""
    before = await snapshot(rt)
    for proposal, reason in stale:
        response = await accept(client, org, proposal["id"], **_accept_body(proposal))
        assert response.status_code == 409, response.text
        assert response.json()["error"] == "proposal_stale"
        assert response.json()["details"]["reason"] == reason
    assert await snapshot(rt) == before

    await proposals.expire_stale(rt, rt.clock.now())
    await outbound.deliver_due(rt, rt.clock.now())
    audit = await client.get(
        "/v1/audit", params={"action": "proposal.expired"}, headers=org.headers
    )
    audited = [entry["detail"]["proposal_id"] for entry in audit.json()["entries"]]
    notified = [n["data"]["proposal_id"] for n in host.of_type("proposal.expired")]
    for proposal, reason in stale:
        expired = await get_proposal(client, org, proposal["id"])
        assert (expired["status"], expired["expire_reason"]) == ("expired", reason)
        assert proposal["id"] in notified
        assert proposal["id"] in audited
        again = await accept(client, org, proposal["id"], **_accept_body(proposal))
        assert (again.status_code, again.json()["error"]) == (409, "proposal_not_open")


async def _nothing_more_publishes(rt: Runtime, clock: FakeClock, sent: int = 0) -> None:
    for step in (SLOT_IN, timedelta(days=1), timedelta(days=30)):
        clock.advance(step)
        await tick(rt)
    assert len(fake_channel(rt).calls) == sent


# --- Each staleness cause --------------------------------------------------------------------


async def test_a_proposal_whose_slot_has_passed(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
) -> None:
    proposal = await propose_new_post(rt, campaign, clock.now() + SLOT_IN)
    clock.advance(SLOT_IN)
    await proposals.expire_stale(rt, clock.now())
    # At the slot itself the proposal can still be accepted; one second later it cannot.
    assert (await get_proposal(client, org, proposal["id"]))["status"] == "open"
    clock.advance(1)
    await _assert_stale(client, org, rt, host, (proposal, "slot_passed"))
    await _nothing_more_publishes(rt, clock)


async def test_a_proposal_whose_base_content_changed(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
) -> None:
    target = find_item(campaign, "social", "x", "mid")
    rewrite = await propose(
        rt,
        campaign,
        kind=ProposalKind.REWRITE,
        target_item_id=target["id"],
        proposed_content={"text": "The agent's rewrite"},
    )
    pause_target = await approve(client, org, find_item(campaign, "email"))
    await set_slot(client, org, pause_target["id"], clock.now() + SLOT_IN)
    pause = await propose(rt, campaign, kind=ProposalKind.PAUSE, target_item_id=pause_target["id"])

    edited = await client.put(
        f"/v1/items/{target['id']}/content",
        json={"content": {"text": "Staff wrote this instead"}},
        headers=org.headers,
    )
    assert edited.status_code == 200, edited.text
    regenerated = await client.post(
        f"/v1/campaigns/{campaign['id']}/assets/email/regenerate", json={}, headers=org.headers
    )
    assert regenerated.status_code == 200, regenerated.text

    await _assert_stale(
        client, org, rt, host, (rewrite, "base_content_changed"), (pause, "base_content_changed")
    )
    assert (await get_item(client, org, target["id"]))["content"] == {
        "text": "Staff wrote this instead"
    }


async def test_a_proposal_whose_base_slot_changed(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
) -> None:
    target = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    reschedule = await propose(
        rt,
        campaign,
        kind=ProposalKind.RESCHEDULE,
        target_item_id=target["id"],
        proposed_scheduled_at=clock.now() + timedelta(days=2),
    )
    rewrite = await propose(
        rt,
        campaign,
        kind=ProposalKind.REWRITE,
        target_item_id=target["id"],
        proposed_content={"text": "Written for the old slot"},
    )
    staff_slot = clock.now() + timedelta(days=5)
    await set_slot(client, org, target["id"], staff_slot)

    await _assert_stale(
        client, org, rt, host, (reschedule, "base_slot_changed"), (rewrite, "base_slot_changed")
    )
    item = await get_item(client, org, target["id"])
    assert (item["status"], item["version_no"]) == ("scheduled", 1)


async def test_a_proposal_made_before_a_fact_change(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
    signed_post: SignedPost,
) -> None:
    new_post = await propose_new_post(rt, campaign, clock.now() + SLOT_IN, "Tickets are €12")
    pause_target = await approve(client, org, find_item(campaign, "social", "x", "lastcall"))
    pause = await propose(rt, campaign, kind=ProposalKind.PAUSE, target_item_id=pause_target["id"])
    changed = await signed_post(
        CHANGES, {"delivery_id": "d-1", "type": "updated", "event": {**event, "price": "€15"}}
    )
    assert changed.status_code == 200, changed.text

    # The new post has no item for the fact change to void: only the proposal's own snapshot
    # of the facts version stops content written for the old price.
    await _assert_stale(
        client, org, rt, host, (new_post, "facts_changed"), (pause, "facts_changed")
    )
    await _nothing_more_publishes(rt, clock)


async def test_a_proposal_for_a_cancelled_event_never_publishes(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
    signed_post: SignedPost,
) -> None:
    target = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    new_post = await propose_new_post(rt, campaign, clock.now() + SLOT_IN)
    reschedule = await propose(
        rt,
        campaign,
        kind=ProposalKind.RESCHEDULE,
        target_item_id=target["id"],
        proposed_scheduled_at=clock.now() + SLOT_IN,
    )
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "cancelled"})

    await _assert_stale(
        client, org, rt, host, (new_post, "event_cancelled"), (reschedule, "event_cancelled")
    )
    # EV-5: nothing for the event is published after the cancellation.
    await _nothing_more_publishes(rt, clock)
    after = (await client.get(f"/v1/campaigns/{campaign['id']}", headers=org.headers)).json()
    assert len(after["items"]) == len(campaign["items"])
    assert {i["status"] for i in after["items"] if i["kind"] != "poster"} == {"cancelled"}


async def test_a_proposal_made_before_the_event_sold_out(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
    signed_post: SignedPost,
) -> None:
    new_post = await propose_new_post(rt, campaign, clock.now() + SLOT_IN, "Buy your ticket")
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "sold_out"})
    await _assert_stale(client, org, rt, host, (new_post, "event_sold_out"))
    await _nothing_more_publishes(rt, clock)


async def test_the_sold_out_replacement_is_not_expired_by_the_sell_out_that_caused_it(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    signed_post: SignedPost,
) -> None:
    lastcall = await approve(client, org, find_item(campaign, "social", "x", "lastcall"))
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "sold_out"})
    slot = clock.now() + SLOT_IN
    replacement = await propose_new_post(
        rt, campaign, slot, "Sold out — join the waiting list", replaces_item_id=lastcall["id"]
    )
    assert replacement["event_status"] == "sold_out"

    # A repeated sold-out notification changes nothing either.
    await signed_post(CHANGES, {"delivery_id": "d-2", "type": "sold_out"})
    await proposals.expire_stale(rt, clock.now())
    assert (await get_proposal(client, org, replacement["id"]))["status"] == "open"

    response = await accept(
        client, org, replacement["id"], content_hash=replacement["proposed_content_hash"]
    )
    assert response.status_code == 200, response.text
    assert (await get_item(client, org, lastcall["id"]))["status"] == "cancelled"
    clock.set(slot)
    await tick(rt)
    assert [p.content["text"] for p in fake_channel(rt).posts] == [
        "Sold out — join the waiting list"
    ]


async def test_the_sold_out_replacement_still_expires_when_the_event_is_cancelled(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
    signed_post: SignedPost,
) -> None:
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "sold_out"})
    replacement = await propose_new_post(rt, campaign, clock.now() + SLOT_IN, "Sold out")
    await signed_post(CHANGES, {"delivery_id": "d-2", "type": "cancelled"})
    await _assert_stale(client, org, rt, host, (replacement, "event_cancelled"))
    await _nothing_more_publishes(rt, clock)


@pytest.mark.parametrize(
    "path", ["/v1/events/evt-1001/cancel-pending", "/v1/organisation/cancel-pending"]
)
async def test_a_proposal_made_before_the_kill_switch(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
    path: str,
) -> None:
    # A new post has no item for the kill switch to cancel: `kill_switch_at` stops it.
    new_post = await propose_new_post(rt, campaign, clock.now() + SLOT_IN)
    assert (await post(client, org, path)).status_code == 200
    await _assert_stale(client, org, rt, host, (new_post, "kill_switch"))
    await _nothing_more_publishes(rt, clock)

    # The campaign stays active: a proposal raised after the kill switch is fresh.
    clock.advance(60)
    later = await propose_new_post(rt, campaign, clock.now() + SLOT_IN, "After the kill switch")
    response = await accept(client, org, later["id"], content_hash=later["proposed_content_hash"])
    assert response.status_code == 200, response.text


async def test_a_proposal_whose_target_was_cancelled_or_published(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
) -> None:
    cancelled = find_item(campaign, "social", "x", "mid")
    published = await approve(client, org, find_item(campaign, "email"))
    await set_slot(client, org, published["id"], clock.now() + timedelta(hours=1))
    slot = clock.now() + timedelta(days=3)
    for_cancelled = await propose(
        rt,
        campaign,
        kind=ProposalKind.RESCHEDULE,
        target_item_id=cancelled["id"],
        proposed_scheduled_at=slot,
    )
    for_published = await propose(
        rt, campaign, kind=ProposalKind.PAUSE, target_item_id=published["id"]
    )
    assert (await post(client, org, f"/v1/items/{cancelled['id']}/cancel")).status_code == 200
    clock.advance(timedelta(hours=1))
    await tick(rt)
    assert (await get_item(client, org, published["id"]))["status"] == "published"

    await _assert_stale(
        client,
        org,
        rt,
        host,
        (for_cancelled, "target_cancelled"),
        (for_published, "target_published"),
    )
    assert (await get_item(client, org, published["id"]))["status"] == "published"


async def test_a_replacement_is_refused_once_the_item_it_replaces_went_out(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    lastcall = find_item(campaign, "social", "x", "lastcall")
    replacement = await propose_new_post(
        rt, campaign, clock.now() + SLOT_IN, replaces_item_id=lastcall["id"]
    )
    await approve_and_publish_now(client, org, lastcall)
    await tick(rt)
    sent = len(fake_channel(rt).calls)
    response = await accept(
        client, org, replacement["id"], content_hash=replacement["proposed_content_hash"]
    )
    assert response.status_code == 409, response.text
    assert response.json()["details"]["reason"] == "replaced_item_published"
    after = (await client.get(f"/v1/campaigns/{campaign['id']}", headers=org.headers)).json()
    assert len(after["items"]) == len(campaign["items"])
    await _nothing_more_publishes(rt, clock, sent)


# --- Fresh proposals are left alone ----------------------------------------------------------


async def test_a_fresh_proposal_is_not_expired(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    target = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    await propose_new_post(rt, campaign, clock.now() + SLOT_IN)
    await propose(rt, campaign, kind=ProposalKind.PAUSE, target_item_id=target["id"])
    # Changes to other items of the campaign do not touch these proposals.
    await approve(client, org, find_item(campaign, "email"))
    await proposals.expire_stale(rt, clock.now())
    statuses = [p["status"] for p in await list_proposals(client, org, campaign["id"])]
    assert statuses == ["open", "open"]
