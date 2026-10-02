"""Default slots (architecture §10.1; FR-4). Owner: Phase A.2.

Pure functions of the campaign's creation time, the offset-aware `eventDate` and `Settings`.
Offsets are applied in UTC, so the result is the same instant whatever offset the host sent the
event date in.
"""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from promotor.config import Settings
from promotor.schemas.enums import ItemKind, SlotSource, Variant


def event_date(payload: Mapping[str, Any]) -> datetime | None:
    """The event's `eventDate` from its stored payload, or None if the event has none."""
    raw = payload.get("eventDate")
    return datetime.fromisoformat(raw) if raw else None


def default_slot(
    kind: str,
    variant: str | None,
    *,
    campaign_created_at: datetime,
    event_date: datetime | None,
    settings: Settings,
) -> tuple[datetime | None, SlotSource]:
    """The default slot and its source for an item of this kind and variant.

    A `default` slot with no time is one that cannot be computed yet (the event has no
    `eventDate`); it is filled in when the host supplies the date.
    """
    if kind == ItemKind.LANDING:
        return None, SlotSource.ON_APPROVAL
    if kind != ItemKind.SOCIAL:
        # Email: staff set a time or publish now. The poster asset row is never published.
        return None, SlotSource.NONE
    if variant == Variant.ANNOUNCE:
        return None, SlotSource.ON_APPROVAL
    if variant == Variant.MID:
        if event_date is None:
            return None, SlotSource.DEFAULT
        created = campaign_created_at.astimezone(UTC)
        elapsed = (event_date.astimezone(UTC) - created) * settings.mid_cycle_fraction
        return created + elapsed, SlotSource.DEFAULT
    if variant == Variant.LASTCALL:
        if event_date is None:
            return None, SlotSource.DEFAULT
        offset = timedelta(seconds=settings.last_call_offset_seconds)
        return event_date.astimezone(UTC) - offset, SlotSource.DEFAULT
    # An `extra` post comes from a proposal, which carries its own slot (architecture §14.4).
    return None, SlotSource.NONE
