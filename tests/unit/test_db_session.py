"""Opening the database with a retry (architecture §18; NFR-2). No database is needed."""

from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from promotor.db import session as db_session
from promotor.db.session import wait_for_database


class _Connection:
    def __init__(self, engine: "_Engine") -> None:
        self.engine = engine

    async def __aenter__(self) -> "_Connection":
        self.engine.attempts += 1
        if self.engine.attempts <= self.engine.failures:
            raise OperationalError("SELECT 1", {}, Exception("the compute is waking up"))
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def execute(self, statement: Any) -> None:
        self.engine.statements.append(str(statement))


class _Engine:
    """An engine whose first `failures` connections fail, as Neon's do while it resumes."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.attempts = 0
        self.statements: list[str] = []

    def connect(self) -> _Connection:
        return _Connection(self)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The waits between attempts, recorded and not waited."""
    waited: list[float] = []

    async def sleep(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr(db_session.asyncio, "sleep", sleep)
    return waited


async def test_a_database_that_answers_is_asked_once(sleeps: list[float]) -> None:
    engine = _Engine(failures=0)
    await wait_for_database(engine)  # type: ignore[arg-type]  # a stand-in for AsyncEngine
    assert (engine.attempts, engine.statements, sleeps) == (1, ["SELECT 1"], [])


async def test_a_database_that_is_waking_up_is_tried_again_with_a_longer_wait(
    sleeps: list[float],
) -> None:
    engine = _Engine(failures=3)
    await wait_for_database(engine, delay_seconds=0.5)  # type: ignore[arg-type]
    assert engine.attempts == 4
    assert sleeps == [0.5, 1.0, 1.5]


async def test_a_database_that_stays_down_raises_after_the_last_attempt(
    sleeps: list[float],
) -> None:
    engine = _Engine(failures=10)
    with pytest.raises(OperationalError):
        await wait_for_database(engine, attempts=3)  # type: ignore[arg-type]
    assert engine.attempts == 3
    assert sleeps == [1.0, 2.0]
