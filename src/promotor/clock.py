"""The clock every time-dependent function takes (architecture §17). Frozen.

Production uses `SystemClock`; tests use `tests/fakes/clock.py`. Nothing in the package calls
`datetime.now()` directly.
"""

from datetime import UTC, datetime
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime:
        """The current time as an offset-aware UTC datetime."""
        ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)
