"""EV-4 — Fact changes void approval: the publish pipeline's part.

Event-change intake voids the approval of every *pending* item (`test_ev04_fact_changes_void_
approval.py`). An item that is `publishing` when the change arrives is past that point — but if
its send did not go through, the pipeline must not try again with content written from the old
facts (D4).
"""

import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import update
from tests.conftest import SignedPost
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.helpers import Org, find_item, get_item
from tests.scheduling import approve_and_publish_now, fake_channel, fake_only, tick

from promotor.channels.base import Checkpoint, PublishRequest, PublishResult, TransientError
from promotor.channels.fake import FakeChannelAdapter
from promotor.config import Settings
from promotor.db.models import CampaignItem
from promotor.db.session import session_scope
from promotor.runtime import Runtime
from promotor.schemas.enums import ChannelName
from promotor.webhooks import outbound

CHANGES = "/v1/events/evt-1001/changes"
# Past Settings.publishing_timeout_seconds, inside the grace window.
PAST_TIMEOUT = timedelta(seconds=301)


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return fake_only(settings)


async def _change(signed_post: SignedPost, event: dict[str, Any], **facts: str) -> None:
    body = {"delivery_id": f"d-{uuid.uuid4()}", "type": "updated", "event": {**event, **facts}}
    response = await signed_post(CHANGES, body)
    assert response.status_code == 200, response.text


async def test_a_lost_send_is_not_retried_after_a_fact_changed_meanwhile(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    clock: FakeClock,
    signed_post: SignedPost,
    host: FakeHost,
) -> None:
    fake = fake_channel(rt)
    fake.time_out()
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "publishing"

    # The price changes while the outcome of the send is unknown.
    await _change(signed_post, event, price="€15")
    clock.advance(PAST_TIMEOUT)
    await tick(rt)
    await tick(rt)

    # The channel did not have the post, and it was not sent again with the old price.
    assert len(fake.calls) == 1 and fake.posts == []
    item = await get_item(client, org, email["id"])
    assert item["status"] == "needs_reapproval"
    assert item["approval"]["valid"] is False
    assert item["approval"]["void_reason"] == "fact_change"
    await outbound.deliver_due(rt, clock.now())
    assert email["id"] in [n["data"]["item_id"] for n in host.of_type("item.needs_reapproval")]


class _ChangesFactsMidSend(FakeChannelAdapter):
    """The host's change arrives while the first send is in flight, and that send then fails."""

    def __init__(self, rt: Runtime, change: Callable[[], Awaitable[None]]) -> None:
        super().__init__(rt)
        self.change = change

    async def publish(self, request: PublishRequest, checkpoint: Checkpoint) -> PublishResult:
        if not self.calls:
            self.calls.append(None)  # type: ignore[arg-type]  # a placeholder: counts the call
            await self.change()
            raise TransientError("the channel is busy")
        return await super().publish(request, checkpoint)


@pytest.mark.parametrize(
    "facts",
    [{"price": "€15"}, {"venue": "The Great Hall"}, {"eventDate": "2026-12-08T19:30:00+01:00"}],
)
async def test_a_transient_failure_is_not_retried_after_a_fact_changed_mid_send(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    clock: FakeClock,
    signed_post: SignedPost,
    facts: dict[str, str],
) -> None:
    adapter = _ChangesFactsMidSend(rt, lambda: _change(signed_post, event, **facts))
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    rt.adapters[ChannelName.FAKE] = adapter
    await tick(rt)
    clock.advance(30)
    await tick(rt)
    assert len(adapter.calls) == 1 and adapter.posts == []
    assert (await get_item(client, org, email["id"]))["status"] == "needs_reapproval"


async def test_a_change_that_is_not_to_a_tracked_fact_does_not_stop_the_retry(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    clock: FakeClock,
    signed_post: SignedPost,
) -> None:
    fake = fake_channel(rt)
    fake.time_out()
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)
    await _change(signed_post, event, description="Now with a longer description.")
    clock.advance(PAST_TIMEOUT)
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "published"
    assert len(fake.posts) == 1


async def test_a_change_to_a_fact_the_item_does_not_depend_on_does_not_stop_the_retry(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    clock: FakeClock,
    signed_post: SignedPost,
) -> None:
    fake = fake_channel(rt)
    fake.time_out()
    email = find_item(campaign, "email")
    async with session_scope(rt.sessionmaker) as session:
        await session.execute(
            update(CampaignItem)
            .where(CampaignItem.id == uuid.UUID(email["id"]))
            .values(depends_on=["title", "venue"])
        )
    await approve_and_publish_now(client, org, email)
    await tick(rt)
    await _change(signed_post, event, price="€15")
    clock.advance(PAST_TIMEOUT)
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "published"
    assert len(fake.posts) == 1


async def test_a_send_the_channel_took_is_recorded_even_though_a_fact_changed(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    clock: FakeClock,
    signed_post: SignedPost,
    host: FakeHost,
) -> None:
    fake = fake_channel(rt)
    fake.time_out(accepted=True)
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)
    await _change(signed_post, event, price="€15")
    clock.advance(PAST_TIMEOUT)
    await tick(rt)
    # It is out; the record says so, and the host was told it is affected (FR-6).
    assert (await get_item(client, org, email["id"]))["status"] == "published"
    assert len(fake.calls) == 1 and len(fake.posts) == 1
    await outbound.deliver_due(rt, clock.now())
    [affected] = host.of_type("published_items.affected")
    assert [item["item_id"] for item in affected["data"]["items"]] == [email["id"]]
