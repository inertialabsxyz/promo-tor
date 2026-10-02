"""The clock protocol and the test clock."""

from datetime import UTC, datetime, timedelta

import pytest
from tests.fakes.clock import DEFAULT_START, FakeClock

from promotor.clock import SystemClock


def test_system_clock_is_offset_aware_utc() -> None:
    now = SystemClock().now()
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(0)


def test_fake_clock_only_moves_when_told() -> None:
    clock = FakeClock()
    assert clock.now() == DEFAULT_START
    assert clock.now() == DEFAULT_START
    clock.advance(90)
    assert clock.now() == DEFAULT_START + timedelta(seconds=90)
    clock.advance(timedelta(hours=1))
    assert clock.now() == DEFAULT_START + timedelta(hours=1, seconds=90)


def test_fake_clock_normalises_to_utc_and_rejects_naive_times() -> None:
    clock = FakeClock(datetime.fromisoformat("2026-12-01T19:30:00+01:00"))
    assert clock.now() == datetime(2026, 12, 1, 18, 30, tzinfo=UTC)
    assert clock.now().utcoffset() == timedelta(0)
    with pytest.raises(ValueError):
        FakeClock(datetime(2026, 1, 1))
    with pytest.raises(ValueError):
        clock.set(datetime(2026, 1, 1))
    with pytest.raises(ValueError):
        clock.advance(-1)
