"""Channel name → adapter, and item → channel routing (architecture §11). Frozen.

All four channels plus `fake` are registered. `fake` is only selectable when
`Settings.environment` is not `production`.
"""

from collections.abc import Callable

from promotor.channels.base import ChannelAdapter
from promotor.channels.email import ResendEmailAdapter
from promotor.channels.fake import FakeChannelAdapter
from promotor.channels.instagram import InstagramAdapter
from promotor.channels.landing import LandingAdapter
from promotor.channels.x import XAdapter
from promotor.db.models import CampaignItem
from promotor.runtime import Runtime
from promotor.schemas.enums import ChannelName, ItemKind, Platform

AdapterFactory = Callable[[Runtime], ChannelAdapter]

# Email adapters by `Settings.email_provider` (NFR-6): another provider is a new adapter and an
# entry here.
EMAIL_PROVIDERS: dict[str, AdapterFactory] = {
    "resend": ResendEmailAdapter,
}


def _email_adapter(rt: Runtime) -> ChannelAdapter:
    try:
        factory = EMAIL_PROVIDERS[rt.settings.email_provider]
    except KeyError:
        raise ValueError(f"unknown email provider: {rt.settings.email_provider}") from None
    return factory(rt)


ADAPTERS: dict[ChannelName, AdapterFactory] = {
    ChannelName.LANDING: LandingAdapter,
    ChannelName.EMAIL: _email_adapter,
    ChannelName.X: XAdapter,
    ChannelName.INSTAGRAM: InstagramAdapter,
    ChannelName.FAKE: FakeChannelAdapter,
}


def get_adapter(rt: Runtime, channel: ChannelName) -> ChannelAdapter:
    """The adapter for a channel; one instance per runtime."""
    if channel == ChannelName.FAKE and rt.settings.is_production:
        raise ValueError("the fake channel is not available in production")
    adapter = rt.adapters.get(channel)
    if adapter is None:
        adapter = ADAPTERS[channel](rt)
        rt.adapters[channel] = adapter
    return adapter


def channel_for(rt: Runtime, kind: str, platform: str | None) -> ChannelName | None:
    """The channel an item of this kind publishes to; None for the poster asset row."""
    if kind == ItemKind.POSTER:
        return None
    if rt.settings.fake_channels_only:
        return ChannelName.FAKE
    if kind == ItemKind.LANDING:
        return ChannelName.LANDING
    if kind == ItemKind.EMAIL:
        return ChannelName.EMAIL
    if kind == ItemKind.SOCIAL and platform == Platform.X:
        return ChannelName.X
    if kind == ItemKind.SOCIAL and platform == Platform.INSTAGRAM:
        return ChannelName.INSTAGRAM
    raise ValueError(f"no channel for item kind={kind} platform={platform}")


def adapter_for(rt: Runtime, item: CampaignItem) -> ChannelAdapter:
    """The adapter that publishes this item."""
    channel = channel_for(rt, item.kind, item.platform)
    if channel is None:
        raise ValueError("the poster asset row is not publishable")
    return get_adapter(rt, channel)


def is_enabled(rt: Runtime, channel: ChannelName) -> bool:
    """Whether campaign creation makes items for this channel (architecture §11)."""
    return rt.settings.fake_channels_only or channel in rt.settings.enabled_channels


def enabled_platforms(rt: Runtime) -> list[Platform]:
    """The social platforms promo-kit is asked for."""
    pairs = ((Platform.INSTAGRAM, ChannelName.INSTAGRAM), (Platform.X, ChannelName.X))
    return [platform for platform, channel in pairs if is_enabled(rt, channel)]
