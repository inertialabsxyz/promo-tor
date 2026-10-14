"""Default slot calculation (architecture §10.1; FR-4)."""

from datetime import UTC, datetime, timedelta, timezone

import pytest

from promotor.config import Settings
from promotor.scheduler.offsets import default_slot, event_date, slot_has_passed
from promotor.schemas.enums import SlotSource

CREATED = datetime(2026, 10, 2, 9, 0, tzinfo=UTC)
# 19:30 in Paris on 1 December is 18:30 UTC.
EVENT = datetime(2026, 12, 1, 19, 30, tzinfo=timezone(timedelta(hours=1)))


def _settings(**values: object) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def _slot(
    kind: str,
    variant: str | None = None,
    *,
    event: datetime | None = EVENT,
    settings: Settings | None = None,
) -> tuple[datetime | None, SlotSource]:
    return default_slot(
        kind,
        variant,
        campaign_created_at=CREATED,
        event_date=event,
        settings=settings or _settings(),
        now=CREATED,
    )


@pytest.mark.parametrize(("kind", "variant"), [("social", "announce"), ("landing", None)])
def test_announce_and_the_landing_page_go_out_on_approval(kind: str, variant: str | None) -> None:
    assert _slot(kind, variant) == (None, SlotSource.ON_APPROVAL)
    assert _slot(kind, variant, event=None) == (None, SlotSource.ON_APPROVAL)


def test_mid_is_halfway_between_campaign_creation_and_the_event() -> None:
    slot, source = _slot("social", "mid")
    assert source == SlotSource.DEFAULT
    assert slot == CREATED + (EVENT - CREATED) / 2
    assert slot == datetime(2026, 11, 1, 13, 45, tzinfo=UTC)


def test_last_call_is_48_hours_before_the_event() -> None:
    assert _slot("social", "lastcall") == (
        datetime(2026, 11, 29, 18, 30, tzinfo=UTC),
        SlotSource.DEFAULT,
    )


def test_email_has_no_default_slot() -> None:
    assert _slot("email") == (None, SlotSource.NONE)


@pytest.mark.parametrize(("kind", "variant"), [("social", "extra"), ("poster", None)])
def test_a_proposed_post_and_the_poster_row_get_no_default(kind: str, variant: str | None) -> None:
    assert _slot(kind, variant) == (None, SlotSource.NONE)


@pytest.mark.parametrize("hours", [-8, 0, 1, 5.5, 13])
def test_the_offset_the_event_date_is_given_in_does_not_move_the_slot(hours: float) -> None:
    # The same instant, written in another offset.
    same_instant = EVENT.astimezone(timezone(timedelta(hours=hours)))
    for variant in ("mid", "lastcall"):
        slot, _ = _slot("social", variant, event=same_instant)
        assert slot == _slot("social", variant)[0]
        assert slot is not None and slot.utcoffset() == timedelta(0)


def test_an_event_in_a_non_utc_offset_is_scheduled_at_the_right_instant() -> None:
    # 20:00 in Tokyo is 11:00 UTC the same day; last call is 48 hours before that instant.
    tokyo = datetime(2026, 12, 1, 20, 0, tzinfo=timezone(timedelta(hours=9)))
    assert _slot("social", "lastcall", event=tokyo)[0] == datetime(2026, 11, 29, 11, 0, tzinfo=UTC)
    # 01:00 in New York on the 2nd is 06:00 UTC: the local date differs from the UTC date.
    new_york = datetime(2026, 12, 2, 1, 0, tzinfo=timezone(timedelta(hours=-5)))
    assert _slot("social", "lastcall", event=new_york)[0] == datetime(
        2026, 11, 30, 6, 0, tzinfo=UTC
    )


def test_the_campaign_creation_time_may_carry_an_offset_too() -> None:
    created = CREATED.astimezone(timezone(timedelta(hours=-7)))
    slot, _ = default_slot(
        "social",
        "mid",
        campaign_created_at=created,
        event_date=EVENT,
        settings=_settings(),
        now=CREATED,
    )
    assert slot == _slot("social", "mid")[0]


@pytest.mark.parametrize("variant", ["mid", "lastcall"])
def test_with_no_event_date_mid_and_last_call_get_no_slot(variant: str) -> None:
    # Still a `default` slot, so it is filled in when the host supplies the date.
    assert _slot("social", variant, event=None) == (None, SlotSource.DEFAULT)


def test_the_offsets_are_configuration() -> None:
    settings = _settings(mid_cycle_fraction=0.25, last_call_offset_seconds=3600)
    assert _slot("social", "mid", settings=settings)[0] == CREATED + (EVENT - CREATED) / 4
    assert _slot("social", "lastcall", settings=settings)[0] == datetime(
        2026, 12, 1, 17, 30, tzinfo=UTC
    )


def test_event_date_reads_the_stored_payload() -> None:
    assert event_date({"eventDate": "2026-12-01T19:30:00+01:00"}) == EVENT
    assert event_date({"eventDate": "2026-12-01T18:30:00Z"}) == EVENT
    assert event_date({"eventDate": None}) is None
    assert event_date({"title": "No date yet"}) is None


@pytest.mark.parametrize("variant", ["mid", "lastcall"])
def test_a_default_slot_that_has_passed_is_not_kept(variant: str) -> None:
    slot, source = _slot("social", variant)
    assert slot is not None
    passed = default_slot(
        "social",
        variant,
        campaign_created_at=CREATED,
        event_date=EVENT,
        settings=_settings(),
        now=slot + timedelta(seconds=1),
    )
    assert passed == (None, SlotSource.PASSED)
    # At the slot itself it can still be used.
    at = default_slot(
        "social",
        variant,
        campaign_created_at=CREATED,
        event_date=EVENT,
        settings=_settings(),
        now=slot,
    )
    assert at == (slot, source)


NOW = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("scheduled_at", "source", "passed"),
    [
        (None, SlotSource.PASSED, True),
        (NOW - timedelta(seconds=1), SlotSource.DEFAULT, True),
        (NOW - timedelta(seconds=1), SlotSource.OVERRIDE, True),
        (NOW, SlotSource.DEFAULT, False),
        (NOW + timedelta(hours=1), SlotSource.OVERRIDE, False),
        # An "on approval" slot becomes the time of the approval.
        (NOW - timedelta(days=1), SlotSource.ON_APPROVAL, False),
        (None, SlotSource.ON_APPROVAL, False),
        # No slot yet: the item waits for a date or a time, it has not missed one.
        (None, SlotSource.DEFAULT, False),
        (None, SlotSource.NONE, False),
    ],
)
def test_slot_has_passed(scheduled_at: datetime | None, source: SlotSource, passed: bool) -> None:
    assert slot_has_passed(scheduled_at, source, NOW) is passed
