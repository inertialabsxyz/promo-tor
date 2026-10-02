"""EV-5 — Cancellation is final.

After an event is cancelled, or the kill switch is used for an event or for the whole
organisation, no pending item of it is published (FR-6, FR-12). That holds for an item the
pipeline was in the middle of sending when the cancellation arrived.
"""

import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from tests.conftest import EVENT, SignedPost
from tests.fakes.clock import FakeClock
from tests.helpers import Org, approve, find_item, get_item
from tests.scheduling import (
    approve_and_publish_now,
    fake_channel,
    fake_only,
    post,
    set_slot,
    tick,
)

from promotor.approvals import service as approvals
from promotor.auth import Actor
from promotor.campaigns import service as campaigns
from promotor.config import Settings
from promotor.db.session import session_scope
from promotor.runtime import Runtime
from promotor.schemas.enums import ActorType, ItemKind, Platform, Variant

CHANGES = "/v1/events/evt-1001/changes"
Stop = Callable[[], Awaitable[Any]]


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return fake_only(settings)


@pytest.fixture(params=["event_cancelled", "event_kill_switch", "organisation_kill_switch"])
def stop(
    request: pytest.FixtureRequest, client: httpx.AsyncClient, org: Org, signed_post: SignedPost
) -> Stop:
    """The three ways everything pending is stopped."""

    async def event_cancelled() -> Any:
        response = await signed_post(CHANGES, {"delivery_id": "stop-1", "type": "cancelled"})
        assert response.status_code == 200, response.text

    async def event_kill_switch() -> Any:
        response = await post(client, org, "/v1/events/evt-1001/cancel-pending")
        assert response.status_code == 200, response.text

    async def organisation_kill_switch() -> Any:
        response = await post(client, org, "/v1/organisation/cancel-pending")
        assert response.status_code == 200, response.text

    stops: dict[str, Stop] = {
        "event_cancelled": event_cancelled,
        "event_kill_switch": event_kill_switch,
        "organisation_kill_switch": organisation_kill_switch,
    }
    return stops[request.param]


async def _schedule_everything(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], clock: FakeClock
) -> list[dict[str, Any]]:
    """Approve every item, with slots spread over the next few hours."""
    scheduled = []
    publishable = [item for item in campaign["items"] if item["kind"] != "poster"]
    for index, item in enumerate(publishable):
        await set_slot(client, org, item["id"], clock.now() + timedelta(minutes=30 * (index + 1)))
        scheduled.append(await approve(client, org, item))
    assert {item["status"] for item in scheduled} == {"scheduled"}
    return scheduled


async def _tick_for_a_day(rt: Runtime, clock: FakeClock) -> None:
    """Tick through every slot, then on past the publishing timeout and the grace window."""
    for _ in range(10):
        clock.advance(timedelta(minutes=30))
        await tick(rt)
    for _ in range(2):
        clock.advance(timedelta(hours=10))
        await tick(rt)


async def test_nothing_pending_is_published_after_the_stop(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    stop: Stop,
) -> None:
    scheduled = await _schedule_everything(client, org, campaign, clock)
    await stop()
    await _tick_for_a_day(rt, clock)
    assert fake_channel(rt).calls == []
    for item in scheduled:
        assert (await get_item(client, org, item["id"]))["status"] == "cancelled"


async def test_what_was_published_before_the_stop_stays_and_the_rest_never_goes(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    stop: Stop,
) -> None:
    scheduled = await _schedule_everything(client, org, campaign, clock)
    # The first two slots pass before the stop.
    clock.advance(timedelta(hours=1))
    await tick(rt)
    fake = fake_channel(rt)
    assert len(fake.calls) == 2

    await stop()
    await _tick_for_a_day(rt, clock)
    assert len(fake.calls) == 2
    statuses = [(await get_item(client, org, item["id"]))["status"] for item in scheduled]
    assert statuses == ["published"] * 2 + ["cancelled"] * 6


async def test_a_cancelled_item_cannot_be_brought_back(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    stop: Stop,
) -> None:
    first = (await _schedule_everything(client, org, campaign, clock))[0]
    await stop()
    # Every way staff could put it back on the schedule is refused.
    for response in (
        await client.put(
            f"/v1/items/{first['id']}/schedule", json={"publish_now": True}, headers=org.headers
        ),
        await post(client, org, f"/v1/items/{first['id']}/resume"),
        await client.post(
            f"/v1/items/{first['id']}/approve",
            json={"content_hash": first["content_hash"], "facts_version": first["facts_version"]},
            headers=org.headers,
        ),
        await client.put(
            f"/v1/items/{first['id']}/content",
            json={"content": first["content"]},
            headers=org.headers,
        ),
    ):
        assert response.status_code == 409, response.text
    await _tick_for_a_day(rt, clock)
    assert fake_channel(rt).calls == []


async def test_an_item_caught_mid_send_is_not_sent_again_after_the_stop(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    stop: Stop,
) -> None:
    fake = fake_channel(rt)
    # The send times out and the channel never took the post: the item is left `publishing`.
    fake.time_out()
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "publishing"

    await stop()
    # Recovery finds the channel does not have it — and must not publish it again.
    await _tick_for_a_day(rt, clock)
    assert len(fake.calls) == 1
    assert fake.posts == []
    item = await get_item(client, org, email["id"])
    assert item["status"] == "cancelled"
    assert item["approval"]["valid"] is False


async def test_an_item_waiting_to_be_retried_is_not_sent_after_the_stop(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    stop: Stop,
) -> None:
    fake = fake_channel(rt)
    fake.fail_transient()
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "scheduled"

    await stop()
    await _tick_for_a_day(rt, clock)
    assert len(fake.calls) == 1
    assert fake.posts == []
    assert (await get_item(client, org, email["id"]))["status"] == "cancelled"


async def test_cancelling_one_item_stops_that_item_only(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    scheduled = await _schedule_everything(client, org, campaign, clock)
    response = await post(client, org, f"/v1/items/{scheduled[0]['id']}/cancel")
    assert response.status_code == 200
    await _tick_for_a_day(rt, clock)
    sent = {str(call.request.item_id) for call in fake_channel(rt).calls}
    assert sent == {item["id"] for item in scheduled[1:]}


async def test_the_event_kill_switch_does_not_stop_another_event(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    other_event = {**EVENT, "host_event_ref": "evt-2002", "title": "Autumn Choir"}
    other = (
        await client.post("/v1/campaigns", json={"event": other_event}, headers=org.headers)
    ).json()
    await _schedule_everything(client, org, campaign, clock)
    theirs = await _schedule_everything(client, org, other, clock)

    await post(client, org, "/v1/events/evt-1001/cancel-pending")
    await _tick_for_a_day(rt, clock)
    sent = {str(call.request.item_id) for call in fake_channel(rt).calls}
    assert sent == {item["id"] for item in theirs}


async def test_an_item_approved_after_the_kill_switch_still_publishes(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    await _schedule_everything(client, org, campaign, clock)
    await post(client, org, "/v1/events/evt-1001/cancel-pending")
    clock.advance(timedelta(hours=1))

    # The kill switch stops what was pending; it does not close the campaign. A post added and
    # approved afterwards — as an accepted proposal will be (A.7) — goes out as usual.
    actor = Actor(ActorType.STAFF, "staff-42")
    async with session_scope(rt.sessionmaker) as session:
        row = await campaigns.get_campaign(session, org.id, uuid.UUID(campaign["id"]))
        item = await campaigns.add_item(
            rt,
            session,
            row,
            kind=ItemKind.SOCIAL,
            platform=Platform.X,
            variant=Variant.EXTRA,
            content={"text": "We are back on — new date soon"},
            created_by=actor.ref,
        )
        version = await campaigns.current_version(session, item)
        assert version is not None
        item.scheduled_at = clock.now() + timedelta(hours=1)
        await approvals.approve(
            rt, session, item, content_hash=version.content_hash, facts_version=1, actor=actor
        )
        item_id = str(item.id)
    await _tick_for_a_day(rt, clock)
    [call] = fake_channel(rt).calls
    assert str(call.request.item_id) == item_id
    assert (await get_item(client, org, item_id))["status"] == "published"
