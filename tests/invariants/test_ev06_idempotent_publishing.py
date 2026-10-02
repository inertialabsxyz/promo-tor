"""EV-6 — Idempotent publishing.

Retrying a publish after a timeout or a crash produces exactly one post (FR-5, NFR-2). The fake
channel does not de-duplicate — publishing twice makes two posts — so every "exactly one"
below is the pipeline's doing: claim with `FOR UPDATE SKIP LOCKED`, and ask the channel before
sending again (architecture §10.2, §10.3).
"""

import asyncio
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.helpers import Org, approve, find_item, get_item
from tests.scheduling import (
    approve_and_publish_now,
    attempts,
    fake_channel,
    fake_only,
    tick,
)

from promotor.channels.fake import SimulatedCrash
from promotor.config import Settings
from promotor.db.models import WebhookOutbox
from promotor.runtime import Runtime
from promotor.webhooks import outbound

# Settings.publishing_timeout_seconds is 300.
BEFORE_TIMEOUT = timedelta(seconds=299)
AFTER_TIMEOUT = timedelta(seconds=2)


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return fake_only(settings)


def _second_worker(rt: Runtime) -> Runtime:
    """Another worker process: its own runtime, the same database, clock and channel."""
    return Runtime(
        settings=rt.settings,
        clock=rt.clock,
        sessionmaker=rt.sessionmaker,
        http=rt.http,
        adapters=rt.adapters,
    )


async def _published_notifications(rt: Runtime) -> int:
    async with rt.sessionmaker() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(WebhookOutbox)
            .where(WebhookOutbox.event_type == "item.published")
        )
    return int(count or 0)


async def test_a_published_item_is_never_sent_again(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    for _ in range(5):
        await tick(rt)
        clock.advance(timedelta(minutes=10))
    fake = fake_channel(rt)
    assert len(fake.calls) == 1 and len(fake.posts) == 1
    assert len(await attempts(rt, email["id"])) == 1


async def test_a_timeout_the_channel_did_not_take_is_retried_once_recovery_is_due(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    fake = fake_channel(rt)
    fake.time_out()
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "publishing"
    assert len(fake.calls) == 1 and fake.posts == []

    # Until the publishing timeout has passed the item is left alone: its send may still be
    # in flight on another worker.
    clock.advance(BEFORE_TIMEOUT)
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "publishing"
    assert len(fake.calls) == 1 and fake.reconcile_calls == []

    clock.advance(AFTER_TIMEOUT)
    await tick(rt)
    item = await get_item(client, org, email["id"])
    assert item["status"] == "published"
    # The channel was asked first; only because it did not have the post was it sent again.
    assert fake.reconcile_calls[0] == f"{email['id']}:{email['current_version_id']}"
    assert len(fake.calls) == 2
    assert len(fake.posts) == 1
    first, second = await attempts(rt, email["id"])
    assert (first.outcome, second.outcome) == ("retry", "published")
    assert first.idempotency_key == second.idempotency_key


async def test_a_timeout_the_channel_did_take_is_recorded_not_sent_again(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    fake = fake_channel(rt)
    fake.time_out(accepted=True)
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "publishing"
    assert len(fake.posts) == 1

    clock.advance(BEFORE_TIMEOUT + AFTER_TIMEOUT)
    for _ in range(3):
        await tick(rt)
    item = await get_item(client, org, email["id"])
    assert item["status"] == "published"
    assert item["published_ref"] == fake.posts[0].result.ref
    assert len(fake.calls) == 1
    assert len(fake.posts) == 1
    [attempt] = await attempts(rt, email["id"])
    assert attempt.outcome == "published"
    assert await _published_notifications(rt) == 1


async def test_a_crash_after_the_channel_accepted_yields_exactly_one_post(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    fake = fake_channel(rt)
    fake.crash_after_accepting()
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    with pytest.raises(SimulatedCrash):
        await tick(rt)
    # The worker died between sending and recording: the item is still `publishing`.
    assert (await get_item(client, org, email["id"]))["status"] == "publishing"
    assert len(fake.posts) == 1

    # A new worker starts. It does not re-send blindly.
    restarted = _second_worker(rt)
    await tick(restarted)
    assert len(fake.calls) == 1
    clock.advance(BEFORE_TIMEOUT + AFTER_TIMEOUT)
    await tick(restarted)
    await tick(restarted)

    item = await get_item(client, org, email["id"])
    assert item["status"] == "published"
    assert item["published_ref"] == "fake-1"
    assert len(fake.calls) == 1
    assert len(fake.posts_for(f"{email['id']}:{email['current_version_id']}")) == 1


async def test_a_crash_is_reconciled_even_when_the_grace_window_has_passed(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    fake = fake_channel(rt)
    fake.crash_after_accepting()
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    with pytest.raises(SimulatedCrash):
        await tick(rt)
    # A long outage: far past the grace window. The post is out, and is recorded as such.
    clock.advance(timedelta(days=2))
    await tick(rt)
    item = await get_item(client, org, email["id"])
    assert (item["status"], item["failure_code"]) == ("published", None)
    assert len(fake.calls) == 1 and len(fake.posts) == 1


async def test_a_lost_send_is_not_retried_once_the_grace_window_has_passed(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    fake = fake_channel(rt)
    fake.time_out()
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)
    clock.advance(timedelta(days=2))
    await tick(rt)
    await tick(rt)
    item = await get_item(client, org, email["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "missed_slot")
    assert len(fake.calls) == 1 and fake.posts == []


async def test_an_error_reported_after_the_channel_accepted_does_not_double_post(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    fake = fake_channel(rt)
    # The channel took the post and then answered with an error that looks retryable.
    fake.fail_transient(accepted=True)
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "scheduled"
    clock.advance(30)
    await tick(rt)
    item = await get_item(client, org, email["id"])
    assert (item["status"], item["published_ref"]) == ("published", "fake-1")
    assert len(fake.calls) == 1
    assert len(fake.posts) == 1


async def test_two_workers_ticking_at_once_send_each_item_once(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    fake = fake_channel(rt)
    # Each send takes long enough for the two ticks to overlap.
    fake.delay_seconds = 0.05
    due = [
        await approve_and_publish_now(client, org, find_item(campaign, "email")),
        await approve(client, org, find_item(campaign, "landing")),
        await approve(client, org, find_item(campaign, "social", "x", "announce")),
        await approve(client, org, find_item(campaign, "social", "instagram", "announce")),
    ]
    other = _second_worker(rt)
    await asyncio.gather(tick(rt), tick(other), tick(rt), tick(other))

    assert len(fake.calls) == 4
    assert sorted(str(call.request.item_id) for call in fake.calls) == sorted(
        item["id"] for item in due
    )
    assert len(fake.posts) == 4
    for item in due:
        assert (await get_item(client, org, item["id"]))["status"] == "published"
        assert len(await attempts(rt, item["id"])) == 1
    assert await _published_notifications(rt) == 4


async def test_two_workers_recovering_at_once_record_the_post_once(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
) -> None:
    fake = fake_channel(rt)
    fake.crash_after_accepting()
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    with pytest.raises(SimulatedCrash):
        await tick(rt)
    clock.advance(BEFORE_TIMEOUT + AFTER_TIMEOUT)
    other = _second_worker(rt)
    await asyncio.gather(tick(rt), tick(other), tick(rt), tick(other))

    assert (await get_item(client, org, email["id"]))["status"] == "published"
    assert len(fake.calls) == 1 and len(fake.posts) == 1
    # The host hears about it once.
    await outbound.deliver_due(rt, clock.now())
    assert len(host.of_type("item.published")) == 1


async def test_two_workers_retrying_a_lost_send_at_once_post_it_once(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    fake = fake_channel(rt)
    fake.time_out()
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)
    fake.delay_seconds = 0.05
    clock.advance(BEFORE_TIMEOUT + AFTER_TIMEOUT)
    other = _second_worker(rt)
    await asyncio.gather(tick(rt), tick(other), tick(rt), tick(other))

    assert (await get_item(client, org, email["id"]))["status"] == "published"
    assert len(fake.calls) == 2
    assert len(fake.posts) == 1
