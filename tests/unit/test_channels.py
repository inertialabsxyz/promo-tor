"""The channel protocol, registry and routing (architecture §11)."""

from typing import Any, cast

import pytest
from tests.fakes.clock import FakeClock

from promotor.channels import registry
from promotor.channels.base import (
    ChannelAdapter,
    MemoryCheckpoint,
    PermanentError,
    TransientError,
)
from promotor.config import Settings
from promotor.db.models import CampaignItem
from promotor.runtime import Runtime
from promotor.schemas.enums import ChannelName, FailureCode, Platform


def _rt(**values: object) -> Runtime:
    settings = Settings(_env_file=None, **values)  # type: ignore[arg-type]
    return Runtime(
        settings=settings, clock=FakeClock(), sessionmaker=cast(Any, None), http=cast(Any, None)
    )


def _item(kind: str, platform: str | None = None) -> CampaignItem:
    return CampaignItem(kind=kind, platform=platform)


def test_all_four_channels_and_the_fake_are_registered() -> None:
    assert set(registry.ADAPTERS) == set(ChannelName)
    rt = _rt()
    for channel in ChannelName:
        adapter = registry.get_adapter(rt, channel)
        assert isinstance(adapter, ChannelAdapter)
        assert adapter.channel == channel
        # One instance per runtime.
        assert registry.get_adapter(rt, channel) is adapter


@pytest.mark.parametrize(
    ("kind", "platform", "channel"),
    [
        ("landing", None, ChannelName.LANDING),
        ("email", None, ChannelName.EMAIL),
        ("social", "x", ChannelName.X),
        ("social", "instagram", ChannelName.INSTAGRAM),
    ],
)
def test_items_are_routed_to_their_channel(
    kind: str, platform: str | None, channel: ChannelName
) -> None:
    rt = _rt()
    assert registry.adapter_for(rt, _item(kind, platform)).channel == channel
    # With only the fake enabled, every item is routed to the fake.
    assert registry.adapter_for(_rt(enabled_channels="fake"), _item(kind, platform)).channel == (
        ChannelName.FAKE
    )


def test_the_poster_asset_row_has_no_channel() -> None:
    assert registry.channel_for(_rt(), "poster", None) is None
    with pytest.raises(ValueError):
        registry.adapter_for(_rt(), _item("poster"))


def test_the_fake_is_not_available_in_production() -> None:
    rt = _rt(environment="production")
    with pytest.raises(ValueError, match="production"):
        registry.get_adapter(rt, ChannelName.FAKE)


def test_the_email_adapter_is_chosen_by_the_provider_setting() -> None:
    assert type(registry.get_adapter(_rt(), ChannelName.EMAIL)).__name__ == "ResendEmailAdapter"
    with pytest.raises(ValueError, match="unknown email provider"):
        registry.get_adapter(_rt(email_provider="pigeon"), ChannelName.EMAIL)


def test_enabled_platforms_follow_the_enabled_channels() -> None:
    assert registry.enabled_platforms(_rt()) == [Platform.INSTAGRAM, Platform.X]
    assert registry.enabled_platforms(_rt(enabled_channels="landing,x")) == [Platform.X]
    assert registry.enabled_platforms(_rt(enabled_channels="landing")) == []
    # Fake-only: items are created as if all four channels were enabled.
    fake = _rt(enabled_channels="fake")
    assert registry.enabled_platforms(fake) == [Platform.INSTAGRAM, Platform.X]
    assert registry.is_enabled(fake, ChannelName.EMAIL)
    assert not registry.is_enabled(_rt(enabled_channels="landing"), ChannelName.EMAIL)


def test_a_test_can_substitute_an_adapter() -> None:
    rt = _rt()
    sentinel = cast(ChannelAdapter, object())
    rt.adapters[ChannelName.X] = sentinel
    assert registry.adapter_for(rt, _item("social", "x")) is sentinel


async def test_memory_checkpoint_merges_saved_values() -> None:
    checkpoint = MemoryCheckpoint({"container_id": "1"})
    await checkpoint.save(published=True)
    assert checkpoint.data == {"container_id": "1", "published": True}


def test_channel_errors_carry_what_the_pipeline_needs() -> None:
    error = PermanentError(FailureCode.CONNECTION_EXPIRED)
    assert error.failure_code == FailureCode.CONNECTION_EXPIRED
    assert str(error) == "connection_expired"
    assert str(PermanentError(FailureCode.CHANNEL_ERROR, "rejected")) == "rejected"
    assert not isinstance(TransientError("later"), PermanentError)
