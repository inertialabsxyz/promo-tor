"""The publish pipeline against the fake channel (FR-5, NFR-2, NFR-5; architecture §10.2, §10.3)."""

import time
import uuid
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from tests.conftest import SignedPost
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.helpers import Org, approve, approve_as_accepted_proposal, find_item, get_item
from tests.scheduling import (
    adapter_checkpoint,
    approve_and_publish_now,
    attempts,
    audit_actions,
    fake_channel,
    fake_only,
    metric,
    publish_now,
    set_slot,
    tick,
)

from promotor.channels.base import (
    Checkpoint,
    ConstraintViolation,
    ItemContent,
    PublishRequest,
    PublishResult,
    TransientError,
)
from promotor.channels.fake import FakeChannelAdapter
from promotor.config import Settings
from promotor.hashing import content_hash
from promotor.publisher import pipeline
from promotor.runtime import Runtime
from promotor.schemas.enums import AgentTrigger, ChannelName, FailureCode
from promotor.webhooks import outbound


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return fake_only(settings)


async def _deliver(rt: Runtime) -> None:
    await outbound.deliver_due(rt, rt.clock.now())


async def test_an_approved_item_is_published_at_its_slot_and_recorded(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
) -> None:
    fake = fake_channel(rt)
    published_before = metric("promotor_items_published_total", channel="fake")
    latency_before = metric("promotor_publish_latency_seconds_count", channel="fake")
    scheduled_before = metric("promotor_items_scheduled_total", channel="fake")

    email = await approve(client, org, find_item(campaign, "email"))
    await publish_now(client, org, email["id"])
    clock.advance(20)
    await tick(rt)

    item = await get_item(client, org, email["id"])
    assert item["status"] == "published"
    assert item["published_ref"] == "fake-1"
    assert item["published_url"] == "https://fake.invalid/posts/fake-1"
    assert item["published_at"] == "2026-10-02T09:00:20Z"
    assert item["failure_code"] is None
    assert item["approval"]["valid"] is True

    # Exactly the approved content went to the channel, once.
    [call] = fake.calls
    assert call.content == email["content"]
    assert content_hash(call.content) == email["approval"]["content_hash"]
    assert len(fake.posts) == 1

    [attempt] = await attempts(rt, email["id"])
    assert (attempt.attempt_no, attempt.outcome, attempt.error) == (1, "published", None)
    assert attempt.idempotency_key == f"{email['id']}:{email['current_version_id']}"
    assert attempt.finished_at is not None
    assert adapter_checkpoint(attempt) == {"ref": "fake-1"}

    # The audit trail shows the approval and the publish (FR-14).
    assert await audit_actions(client, org, email["id"]) == [
        "item.approved",
        "item.published",
        "item.slot_set",
    ]
    audit = await client.get("/v1/audit", params={"action": "item.published"}, headers=org.headers)
    [entry] = audit.json()["entries"]
    assert (entry["actor_type"], entry["actor_ref"]) == ("system", None)
    assert entry["detail"] == {
        "version_id": email["current_version_id"],
        "content_hash": email["content_hash"],
        "attempt_no": 1,
        "published_ref": "fake-1",
        "published_url": "https://fake.invalid/posts/fake-1",
    }

    # The host is told (FR-13).
    await _deliver(rt)
    [notification] = host.of_type("item.published")
    assert notification["data"] == {
        "item_id": email["id"],
        "campaign_id": campaign["id"],
        "host_event_ref": "evt-1001",
        "kind": "email",
        "platform": None,
        "variant": None,
        "status": "published",
        "failure_code": None,
        "published_ref": "fake-1",
        "published_url": "https://fake.invalid/posts/fake-1",
    }

    # NFR-5: scheduled and published per channel, and latency against the scheduled time.
    assert metric("promotor_items_scheduled_total", channel="fake") == scheduled_before + 1
    assert metric("promotor_items_published_total", channel="fake") == published_before + 1
    assert metric("promotor_publish_latency_seconds_count", channel="fake") == latency_before + 1


async def test_publish_latency_is_measured_against_the_scheduled_time(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    before = metric("promotor_publish_latency_seconds_sum", channel="fake")
    await approve_and_publish_now(client, org, find_item(campaign, "email"))
    clock.advance(45)
    await tick(rt)
    assert metric("promotor_publish_latency_seconds_sum", channel="fake") == before + 45


async def test_nothing_is_published_before_its_slot(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    mid = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    await tick(rt)
    clock.advance(timedelta(days=20))
    await tick(rt)
    assert fake_channel(rt).calls == []
    assert (await get_item(client, org, mid["id"]))["status"] == "scheduled"
    assert await attempts(rt, mid["id"]) == []


async def test_the_adapter_receives_what_it_needs_to_publish(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
) -> None:
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    post = await approve(client, org, find_item(campaign, "social", "instagram", "announce"))
    await tick(rt)
    requests = {call.request.item_id: call.request for call in fake_channel(rt).calls}
    email_request = requests[uuid.UUID(email["id"])]
    assert email_request.kind == "email"
    assert (email_request.platform, email_request.variant) == (None, None)
    # The provider list ID an email goes to (D5) — and only an email.
    assert email_request.email_list_id == "aud_123"
    assert email_request.organisation_id == org.id
    assert str(email_request.campaign_id) == campaign["id"]
    assert email_request.host_event_ref == "evt-1001"
    assert email_request.event["title"] == event["title"]
    assert email_request.content_hash == email["content_hash"]

    post_request = requests[uuid.UUID(post["id"])]
    assert (post_request.kind, post_request.platform, post_request.variant) == (
        "social",
        "instagram",
        "announce",
    )
    assert post_request.email_list_id is None
    assert post_request.idempotency_key == f"{post['id']}:{post['current_version_id']}"


async def test_a_permanent_error_fails_the_item_and_tells_the_host(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    host: FakeHost,
) -> None:
    fake = fake_channel(rt)
    failed_before = metric(
        "promotor_items_failed_total", channel="fake", failure_code="connection_expired"
    )
    fake.fail_permanent(FailureCode.CONNECTION_EXPIRED, message="the token was revoked")
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)

    item = await get_item(client, org, email["id"])
    assert item["status"] == "failed"
    assert item["failure_code"] == "connection_expired"
    assert item["failure_detail"] == "the token was revoked"
    assert item["published_ref"] is None
    [attempt] = await attempts(rt, email["id"])
    assert (attempt.outcome, attempt.error) == ("failed", "the token was revoked")
    assert "item.failed" in await audit_actions(client, org, email["id"])
    await _deliver(rt)
    [notification] = host.of_type("item.failed")
    assert notification["data"]["item_id"] == email["id"]
    assert notification["data"]["status"] == "failed"
    assert notification["data"]["failure_code"] == "connection_expired"
    assert (
        metric("promotor_items_failed_total", channel="fake", failure_code="connection_expired")
        == failed_before + 1
    )

    # It is not tried again on its own.
    await tick(rt)
    assert len(fake.calls) == 1


async def test_a_secret_in_a_channel_error_is_not_stored_or_shown(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    fake_channel(rt).fail_permanent(message="rejected: Bearer abcdefghijklmnop1234 is invalid")
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)
    item = await get_item(client, org, email["id"])
    assert item["failure_detail"] == "rejected: [REDACTED] is invalid"
    [attempt] = await attempts(rt, email["id"])
    assert attempt.error == "rejected: [REDACTED] is invalid"


async def test_a_transient_error_returns_the_item_to_scheduled_for_the_next_tick(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    fake = fake_channel(rt)
    fake.fail_transient()
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)
    waiting = await get_item(client, org, email["id"])
    assert (waiting["status"], waiting["failure_code"]) == ("scheduled", None)

    clock.advance(30)
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "published"
    first, second = await attempts(rt, email["id"])
    assert (first.attempt_no, first.outcome, first.error) == (
        1,
        "retry",
        "the fake channel is busy",
    )
    assert (second.attempt_no, second.outcome) == (2, "published")
    # The same key for every attempt at this content (EV-6).
    assert first.idempotency_key == second.idempotency_key
    assert len(fake.calls) == 2 and len(fake.posts) == 1


async def test_transient_errors_are_retried_until_the_grace_window_ends(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    fake = fake_channel(rt)
    fake.fail_transient(times=100)
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    for _ in range(4):
        await tick(rt)
        clock.advance(timedelta(minutes=30))
    assert (await get_item(client, org, email["id"]))["status"] == "scheduled"
    assert len(fake.calls) == 4

    # Two hours and a tick after the slot, the window has closed.
    clock.advance(30)
    await tick(rt)
    item = await get_item(client, org, email["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "missed_slot")
    assert len(fake.calls) == 4


async def test_content_that_breaks_a_channel_constraint_is_not_sent(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    fake = fake_channel(rt)
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    # The limit changed after the item was approved: checked again before publishing (EV-8).
    fake.violations = [ConstraintViolation("too_long", "the subject is over the limit", "subject")]
    await tick(rt)
    item = await get_item(client, org, email["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "constraint_violation")
    assert item["failure_detail"] == "too_long: the subject is over the limit"
    assert fake.calls == []
    assert await attempts(rt, email["id"]) == []


class _NotBuiltAdapter(FakeChannelAdapter):
    """An adapter as a later phase's stub leaves it (architecture §3.1)."""

    async def validate(self, content: ItemContent) -> list[ConstraintViolation]:
        raise NotImplementedError("Phase A.N")

    async def publish(self, request: PublishRequest, checkpoint: Checkpoint) -> PublishResult:
        raise NotImplementedError("Phase A.N")


async def test_an_item_for_a_channel_that_is_not_built_fails_with_channel_error(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    # A later phase's adapter is still a stub: its `publish` raises NotImplementedError.
    rt.adapters[ChannelName.FAKE] = _NotBuiltAdapter(rt)
    landing = await approve(client, org, find_item(campaign, "landing"))
    assert landing["status"] == "scheduled"
    await tick(rt)
    item = await get_item(client, org, landing["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "channel_error")
    assert item["failure_detail"] == "the channel is not built yet"


async def test_publishing_and_failing_raise_the_agent_triggers(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raised: list[tuple[str, AgentTrigger, datetime]] = []

    async def enqueue(
        rt: Runtime, session: Any, campaign_id: uuid.UUID, trigger: AgentTrigger, when: datetime
    ) -> None:
        raised.append((str(campaign_id), trigger, when))

    monkeypatch.setattr(pipeline.triggers, "enqueue", enqueue)
    await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)
    # A review a configurable time after the item is published (FR-16).
    review_at = clock.now() + timedelta(seconds=rt.settings.agent_post_review_delay_seconds)
    assert raised == [(campaign["id"], AgentTrigger.POST_PUBLISHED, review_at)]

    raised.clear()
    fake_channel(rt).fail_permanent()
    await approve(client, org, find_item(campaign, "landing"))
    await tick(rt)
    assert raised == [(campaign["id"], AgentTrigger.PUBLISH_FAILED, clock.now())]


async def test_a_failing_agent_trigger_does_not_block_the_publish(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    host: FakeHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import text

    async def broken(rt: Runtime, session: Any, *args: Any) -> None:
        # Fails inside the database, which would abort the surrounding transaction if the
        # pipeline did not isolate it.
        await session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(pipeline.triggers, "enqueue", broken)
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "published"
    assert len(fake_channel(rt).posts) == 1
    await _deliver(rt)
    assert len(host.of_type("item.published")) == 1


async def test_a_sold_out_event_does_not_block_what_is_scheduled(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    await signed_post("/v1/events/evt-1001/changes", {"delivery_id": "d-1", "type": "sold_out"})
    # The sold-out replacement is approved by accepting its proposal (architecture §14.4), and
    # must still go out.
    replacement = find_item(campaign, "social", "x", "announce")
    await approve_as_accepted_proposal(rt, replacement)
    assert (await get_item(client, org, replacement["id"]))["status"] == "scheduled"
    await tick(rt)
    assert (await get_item(client, org, replacement["id"]))["status"] == "published"


class _TwoStepAdapter(FakeChannelAdapter):
    """Publishes in two steps, like Instagram: it fails once between them."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(rt)
        self.seen: list[dict[str, Any]] = []

    async def publish(self, request: PublishRequest, checkpoint: Checkpoint) -> PublishResult:
        self.seen.append(dict(checkpoint.data))
        if "container_id" not in checkpoint.data:
            await checkpoint.save(container_id="c-1")
            raise TransientError("the container is not ready")
        return await super().publish(request, checkpoint)


async def test_the_checkpoint_survives_into_the_next_attempt(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    adapter = _TwoStepAdapter(rt)
    rt.adapters[ChannelName.FAKE] = adapter
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "published"
    # The second attempt resumed from what the first one saved.
    assert adapter.seen == [{}, {"container_id": "c-1"}]
    first, second = await attempts(rt, email["id"])
    assert adapter_checkpoint(first) == {"container_id": "c-1"}
    assert adapter_checkpoint(second) == {"container_id": "c-1", "ref": "fake-1"}


class _BrokenForEmailAdapter(FakeChannelAdapter):
    async def validate(self, content: Any) -> list[ConstraintViolation]:
        if "subject" in content:
            raise RuntimeError("the adapter has a bug")
        return []


async def test_an_item_the_pipeline_cannot_process_does_not_stop_the_others(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    landing = await approve(client, org, find_item(campaign, "landing"))
    announce = await approve(client, org, find_item(campaign, "social", "x", "announce"))
    rt.adapters[ChannelName.FAKE] = _BrokenForEmailAdapter(rt)
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "scheduled"
    for item in (landing, announce):
        assert (await get_item(client, org, item["id"]))["status"] == "published"


async def test_a_hung_publish_is_abandoned_at_the_publishing_timeout(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    rt.settings.publishing_timeout_seconds = 1
    fake = fake_channel(rt)
    fake.delay_seconds = 30
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    started = time.monotonic()
    await tick(rt)
    assert time.monotonic() - started < 10
    # The outcome is unknown, so the item stays `publishing` for recovery (§10.3).
    assert (await get_item(client, org, email["id"]))["status"] == "publishing"
    [attempt] = await attempts(rt, email["id"])
    assert (attempt.finished_at, attempt.outcome) == (None, None)


async def test_a_slot_given_with_an_offset_publishes_at_that_instant(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    email = await approve(client, org, find_item(campaign, "email"))
    await set_slot(client, org, email["id"], "2026-10-02T12:00:00+02:00")
    clock.advance(timedelta(minutes=59))
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "scheduled"
    clock.advance(timedelta(minutes=1))
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "published"


async def test_an_item_whose_slot_was_moved_later_before_the_claim_is_not_sent(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    fake = fake_channel(rt)
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    # The tick listed the item as due; before it was claimed, staff moved its slot later.
    await set_slot(client, org, email["id"], clock.now() + timedelta(hours=1))
    await pipeline.publish_item(rt, uuid.UUID(email["id"]), clock.now())
    assert fake.calls == []
    assert (await get_item(client, org, email["id"]))["status"] == "scheduled"
    assert await attempts(rt, email["id"]) == []


async def test_a_send_that_returns_after_recovery_took_the_item_over_records_nothing(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
) -> None:
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    item_id = uuid.UUID(email["id"])
    # One worker claims the item, and its send is still running when the publishing timeout
    # passes: another worker's recovery asks the channel, which does not have the post.
    slow = await pipeline._claim(rt, item_id, clock.now())
    assert slow is not None
    clock.advance(timedelta(seconds=rt.settings.publishing_timeout_seconds + 1))
    await pipeline.recover_stuck(rt, clock.now())
    assert (await get_item(client, org, email["id"]))["status"] == "scheduled"

    # The slow send returns now. Its attempt is closed, so it records nothing.
    late = PublishResult(ref="late-1")
    await pipeline._record(rt, slow, late)
    item = await get_item(client, org, email["id"])
    assert (item["status"], item["published_ref"]) == ("scheduled", None)

    # Nor does it once the next attempt is under way: that attempt asks the channel itself.
    retry = await pipeline._claim(rt, item_id, clock.now())
    assert retry is not None and retry.retry
    await pipeline._record(rt, slow, late)
    item = await get_item(client, org, email["id"])
    assert (item["status"], item["published_ref"]) == ("publishing", None)
    first, second = await attempts(rt, email["id"])
    assert (first.outcome, second.outcome) == ("retry", None)
    await _deliver(rt)
    assert host.of_type("item.published") == []
