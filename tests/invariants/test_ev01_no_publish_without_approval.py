"""EV-1 — No publish without approval.

An item without a valid approval is never sent to a channel (FR-3, FR-5, D2). The pipeline is
driven with the fake clock and the recording fake channel; every test asserts on what the channel
was — and was not — handed.
"""

import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import update
from tests.conftest import SignedPost
from tests.fakes.clock import FakeClock
from tests.helpers import Org, approve, find_item, get_item
from tests.scheduling import fake_channel, fake_only, post, set_slot, tick

from promotor import hashing
from promotor.approvals import service as approvals
from promotor.config import Settings
from promotor.db.models import CampaignItem, ContentVersion
from promotor.db.session import session_scope
from promotor.runtime import Runtime

CHANGES = "/v1/events/evt-1001/changes"
SLOT_IN = timedelta(hours=1)


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return fake_only(settings)


def _publishable(campaign: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in campaign["items"] if item["kind"] != "poster"]


async def _tick_through_the_slot(rt: Runtime, clock: FakeClock) -> None:
    """Run the pipeline before, at and well after the slot, and past the grace window."""
    for step in (SLOT_IN, timedelta(seconds=30), timedelta(hours=1), timedelta(hours=3)):
        await tick(rt)
        clock.advance(step)
    await tick(rt)


async def test_a_draft_with_a_due_slot_is_never_sent(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    slot = clock.now() + SLOT_IN
    for item in _publishable(campaign):
        await set_slot(client, org, item["id"], slot)
    await _tick_through_the_slot(rt, clock)
    assert fake_channel(rt).calls == []
    for item in _publishable(campaign):
        assert (await get_item(client, org, item["id"]))["status"] == "draft"


async def test_only_the_approved_items_of_a_campaign_are_sent(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    slot = clock.now() + SLOT_IN
    for item in _publishable(campaign):
        await set_slot(client, org, item["id"], slot)
    approved = [
        await approve(client, org, find_item(campaign, "email")),
        await approve(client, org, find_item(campaign, "social", "x", "mid")),
    ]
    await _tick_through_the_slot(rt, clock)
    sent = {str(call.request.item_id) for call in fake_channel(rt).calls}
    assert sent == {item["id"] for item in approved}
    assert len(fake_channel(rt).calls) == 2


async def test_an_item_edited_after_approval_is_not_sent(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    email = await approve(client, org, find_item(campaign, "email"))
    await set_slot(client, org, email["id"], clock.now() + SLOT_IN)
    edited = await client.put(
        f"/v1/items/{email['id']}/content",
        json={"content": {"subject": "Changed", "body_html": "<p>Changed {{unsubscribe}}</p>"}},
        headers=org.headers,
    )
    assert edited.json()["status"] == "draft"
    await _tick_through_the_slot(rt, clock)
    assert fake_channel(rt).calls == []


async def test_an_item_voided_by_a_fact_change_is_not_sent(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    clock: FakeClock,
    signed_post: SignedPost,
) -> None:
    for item in _publishable(campaign):
        await set_slot(client, org, item["id"], clock.now() + SLOT_IN)
        await approve(client, org, item)
    changed = {**event, "price": "€15"}
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "updated", "event": changed})
    await _tick_through_the_slot(rt, clock)
    assert fake_channel(rt).calls == []
    for item in _publishable(campaign):
        assert (await get_item(client, org, item["id"]))["status"] == "needs_reapproval"


async def test_a_paused_item_is_not_sent_until_it_is_resumed(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    email = await approve(client, org, find_item(campaign, "email"))
    await set_slot(client, org, email["id"], clock.now() + SLOT_IN)
    await post(client, org, f"/v1/items/{email['id']}/pause")
    await _tick_through_the_slot(rt, clock)
    assert fake_channel(rt).calls == []

    # Its slot passed while it was held: it is not resumed, and waits for staff to give it a
    # new slot or to publish it now.
    refused = await post(client, org, f"/v1/items/{email['id']}/resume")
    assert (refused.status_code, refused.json()["error"]) == (409, "slot_passed")
    assert (await get_item(client, org, email["id"]))["status"] == "paused"
    await tick(rt)
    assert fake_channel(rt).calls == []


async def test_an_item_made_scheduled_without_an_approval_is_refused_at_the_gate(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    # Not reachable through the API: the row is forced, as a bug or a manual fix might.
    draft = find_item(campaign, "email")
    async with session_scope(rt.sessionmaker) as session:
        await session.execute(
            update(CampaignItem)
            .where(CampaignItem.id == uuid.UUID(draft["id"]))
            .values(status="scheduled", scheduled_at=clock.now())
        )
    await tick(rt)
    assert fake_channel(rt).calls == []
    item = await get_item(client, org, draft["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "approval_invalid")


async def test_an_item_whose_approval_was_voided_while_scheduled_is_refused_at_the_gate(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    email = await approve(client, org, find_item(campaign, "email"))
    await set_slot(client, org, email["id"], clock.now() + SLOT_IN)
    # The approval is voided but the status is left `scheduled`: the gate does not trust the
    # status, it checks the approval.
    async with session_scope(rt.sessionmaker) as session:
        await approvals.void_for_item(
            session, uuid.UUID(email["id"]), reason="test", now=clock.now()
        )
    await _tick_through_the_slot(rt, clock)
    assert fake_channel(rt).calls == []
    item = await get_item(client, org, email["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "approval_invalid")


async def test_an_approval_of_an_older_version_does_not_publish_the_current_one(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    email = await approve(client, org, find_item(campaign, "email"))
    await set_slot(client, org, email["id"], clock.now() + SLOT_IN)
    # A new current version slipped in without voiding the approval or leaving `scheduled`.
    content = {"subject": "Never approved", "body_html": "<p>Not seen {{unsubscribe}}</p>"}
    async with session_scope(rt.sessionmaker) as session:
        version = ContentVersion(
            item_id=uuid.UUID(email["id"]),
            version_no=99,
            content=content,
            content_hash=hashing.content_hash(content),
            source="edited",
            created_at=clock.now(),
        )
        session.add(version)
        await session.flush()
        await session.execute(
            update(CampaignItem)
            .where(CampaignItem.id == uuid.UUID(email["id"]))
            .values(current_version_id=version.id)
        )
    await _tick_through_the_slot(rt, clock)
    assert fake_channel(rt).calls == []
    item = await get_item(client, org, email["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "approval_invalid")


async def test_a_refused_item_is_reported_and_never_retried(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    email = await approve(client, org, find_item(campaign, "email"))
    await set_slot(client, org, email["id"], clock.now() + SLOT_IN)
    async with session_scope(rt.sessionmaker) as session:
        await approvals.void_for_item(
            session, uuid.UUID(email["id"]), reason="test", now=clock.now()
        )
    clock.advance(SLOT_IN)
    for _ in range(3):
        await tick(rt)
    audit = await client.get(
        "/v1/audit", params={"item_id": email["id"], "action": "item.failed"}, headers=org.headers
    )
    [entry] = audit.json()["entries"]
    assert entry["detail"]["failure_code"] == "approval_invalid"
    assert fake_channel(rt).calls == []
