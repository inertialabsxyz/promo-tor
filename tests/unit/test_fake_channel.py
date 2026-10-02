"""The recording fake channel (architecture §11)."""

import uuid
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from tests.fakes.clock import FakeClock

from promotor.channels.base import (
    ChannelAdapter,
    ConstraintViolation,
    MemoryCheckpoint,
    PermanentError,
    PublishedRef,
    PublishRequest,
    TransientError,
)
from promotor.channels.fake import FakeChannelAdapter, SimulatedCrash
from promotor.config import Settings
from promotor.hashing import content_hash
from promotor.runtime import Runtime
from promotor.schemas.enums import FailureCode, ItemKind, Platform, Variant


@pytest.fixture
def fake() -> FakeChannelAdapter:
    rt = Runtime(
        settings=Settings(_env_file=None),  # type: ignore[call-arg]
        clock=FakeClock(),
        sessionmaker=cast(Any, None),
        http=cast(Any, None),
    )
    return FakeChannelAdapter(rt)


def _request(text: str = "Doors at seven", key: str = "item-1:version-1") -> PublishRequest:
    content = {"text": text}
    return PublishRequest(
        item_id=uuid.uuid4(),
        campaign_id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        kind=ItemKind.SOCIAL,
        platform=Platform.X,
        variant=Variant.ANNOUNCE,
        content=content,
        content_hash=content_hash(content),
        idempotency_key=key,
        host_event_ref="evt-1001",
        event={"title": "Midsummer Jazz Night"},
    )


def test_it_is_a_channel_adapter(fake: FakeChannelAdapter) -> None:
    assert isinstance(fake, ChannelAdapter)


async def test_publish_records_the_call_with_the_content_it_received(
    fake: FakeChannelAdapter,
) -> None:
    request = _request()
    checkpoint = MemoryCheckpoint()
    result = await fake.publish(request, checkpoint)
    assert result.ref == "fake-1"
    assert result.url == "https://fake.invalid/posts/fake-1"
    [call] = fake.calls
    assert call.request is request
    assert call.content == {"text": "Doors at seven"}
    assert call.idempotency_key == "item-1:version-1"
    [post] = fake.posts
    assert post.content == {"text": "Doors at seven"} and post.result == result
    assert checkpoint.data == {"ref": "fake-1"}


async def test_the_recorded_content_is_a_copy(fake: FakeChannelAdapter) -> None:
    request = _request()
    await fake.publish(request, MemoryCheckpoint())
    cast(dict[str, Any], request.content)["text"] = "changed afterwards"
    assert fake.calls[0].content == {"text": "Doors at seven"}
    assert fake.posts[0].content == {"text": "Doors at seven"}


async def test_it_can_be_told_to_raise_a_transient_error(fake: FakeChannelAdapter) -> None:
    fake.fail_transient(times=2)
    for _ in range(2):
        with pytest.raises(TransientError):
            await fake.publish(_request(), MemoryCheckpoint())
    assert fake.posts == []
    await fake.publish(_request(), MemoryCheckpoint())
    assert len(fake.calls) == 3 and len(fake.posts) == 1


async def test_a_transient_error_can_come_after_the_channel_took_the_post(
    fake: FakeChannelAdapter,
) -> None:
    fake.fail_transient(accepted=True)
    with pytest.raises(TransientError):
        await fake.publish(_request(), MemoryCheckpoint())
    assert len(fake.posts) == 1


async def test_it_can_be_told_to_raise_a_permanent_error(fake: FakeChannelAdapter) -> None:
    fake.fail_permanent(FailureCode.CONNECTION_EXPIRED)
    with pytest.raises(PermanentError) as raised:
        await fake.publish(_request(), MemoryCheckpoint())
    assert raised.value.failure_code == FailureCode.CONNECTION_EXPIRED
    assert len(fake.calls) == 1 and fake.posts == []


@pytest.mark.parametrize("accepted", [False, True])
async def test_it_can_be_told_to_time_out(fake: FakeChannelAdapter, accepted: bool) -> None:
    fake.time_out(accepted=accepted)
    with pytest.raises(TimeoutError):
        await fake.publish(_request(), MemoryCheckpoint())
    assert len(fake.calls) == 1
    # The channel may have taken the post even though the caller never heard back.
    assert len(fake.posts) == (1 if accepted else 0)


async def test_it_can_succeed_on_the_channel_without_returning(fake: FakeChannelAdapter) -> None:
    fake.crash_after_accepting()
    with pytest.raises(SimulatedCrash):
        await fake.publish(_request(), MemoryCheckpoint())
    assert len(fake.posts) == 1
    # Not an `Exception`: nothing in the pipeline catches it, as after a real crash.
    assert not issubclass(SimulatedCrash, Exception)


async def test_reconcile_finds_a_post_by_idempotency_key(fake: FakeChannelAdapter) -> None:
    assert await fake.reconcile(_request(), MemoryCheckpoint()) is None
    fake.crash_after_accepting()
    with pytest.raises(SimulatedCrash):
        await fake.publish(_request(), MemoryCheckpoint())
    found = await fake.reconcile(_request(), MemoryCheckpoint())
    assert found is not None and found.ref == "fake-1"
    assert await fake.reconcile(_request(key="item-2:version-1"), MemoryCheckpoint()) is None
    assert fake.reconcile_calls == ["item-1:version-1", "item-1:version-1", "item-2:version-1"]


async def test_it_does_not_deduplicate_so_a_double_publish_shows(fake: FakeChannelAdapter) -> None:
    await fake.publish(_request(), MemoryCheckpoint())
    await fake.publish(_request(), MemoryCheckpoint())
    assert len(fake.posts_for("item-1:version-1")) == 2


async def test_the_constraints_it_reports_are_configurable(fake: FakeChannelAdapter) -> None:
    assert await fake.validate({"text": "fine"}) == []
    violation = ConstraintViolation("too_long", "over the limit", "text")
    fake.violations = [violation]
    assert await fake.validate({"text": "fine"}) == [violation]


async def test_metrics_are_scripted(fake: FakeChannelAdapter) -> None:
    published = PublishedRef(
        item_id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        ref="fake-1",
        url=None,
        published_at=datetime(2026, 10, 2, 9, 0, tzinfo=UTC),
    )
    assert await fake.fetch_metrics(published) is None
    fake.metrics["fake-1"] = {"impressions": 120, "engagements": 9}
    sample = await fake.fetch_metrics(published)
    assert sample is not None
    assert sample.source == "fake"
    assert sample.metrics == {"impressions": 120, "engagements": 9}
    assert sample.collected_at == datetime(2026, 10, 2, 9, 0, tzinfo=UTC)
