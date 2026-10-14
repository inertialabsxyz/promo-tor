"""Collecting a published post's metrics when the channel fails (architecture §14.1; FR-15).

A failure is logged once and puts the item on hold; it is not repeated at each tick of the worker
(inertialabsxyz/promo-tor#63). X is `FakeX` behind `httpx.MockTransport`.
"""

from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from structlog.testing import capture_logs
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.promokit import FakePromoKit
from tests.fakes.x import METRICS, FakeX, error_response
from tests.helpers import Org
from tests.scheduling import tick
from tests.xposting import connect_x, post_due, x_settings, x_transport

from promotor.config import Settings
from promotor.db.models import MetricHold, MetricSample
from promotor.metrics import service as metrics
from promotor.runtime import Runtime


@pytest.fixture
def x(clock: FakeClock) -> FakeX:
    return FakeX(clock)


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return x_settings(settings)


@pytest.fixture
def transport(promokit: FakePromoKit, host: FakeHost, x: FakeX) -> httpx.MockTransport:
    return x_transport(promokit, host, x)


@pytest.fixture
async def published(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], x: FakeX
) -> dict[str, Any]:
    """The campaign's X announce post, published."""
    await connect_x(client, org, x)
    post = await post_due(client, org, campaign)
    await tick(rt)
    assert len(x.posts) == 1
    return post


async def _collect(rt: Runtime) -> list[dict[str, Any]]:
    """One pass of the metrics job at the clock's time; the log records it wrote."""
    with capture_logs() as records:
        await metrics.collect_due(rt, rt.clock.now())
    return [record for record in records if record["event"].startswith("metrics_")]


async def _samples(rt: Runtime) -> list[MetricSample]:
    async with rt.sessionmaker() as session:
        return list((await session.scalars(select(MetricSample))).all())


async def _holds(rt: Runtime) -> list[MetricHold]:
    async with rt.sessionmaker() as session:
        return list((await session.scalars(select(MetricHold))).all())


async def test_an_expired_connection_stops_collection_until_it_is_connected_again(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    clock: FakeClock,
    published: dict[str, Any],
) -> None:
    x.end_refresh_tokens()
    clock.advance(timedelta(hours=3))

    [record] = await _collect(rt)

    assert record["event"] == "metrics_collect_stopped"
    assert record["item_id"] == published["id"]
    assert record["failure_code"] == "connection_expired"
    assert "exception" not in record and "exc_info" not in record
    [hold] = await _holds(rt)
    assert (str(hold.item_id), hold.channel, hold.failure_code, hold.retry_at) == (
        published["id"],
        "x",
        "connection_expired",
        None,
    )

    # Nothing is asked of X, and nothing is logged, at the next ticks — for days.
    calls = len(x.calls)
    for _ in range(5):
        clock.advance(timedelta(hours=7))
        assert await _collect(rt) == []
    assert len(x.calls) == calls

    # Connecting again changes the connection: collection starts again.
    await connect_x(client, org, x)
    assert await _collect(rt) == []
    [sample] = await _samples(rt)
    assert str(sample.item_id) == published["id"]
    assert await _holds(rt) == []


async def test_a_platform_refusal_is_logged_once(
    rt: Runtime, x: FakeX, clock: FakeClock, published: dict[str, Any]
) -> None:
    """A refusal that no retry can pass (for example, X's plan does not allow the call)."""
    x.respond(METRICS, error_response("client_forbidden"))

    [record] = await _collect(rt)

    assert (record["event"], record["failure_code"]) == ("metrics_collect_stopped", "channel_error")
    calls = len(x.calls)
    clock.advance(timedelta(minutes=30))
    assert await _collect(rt) == []
    assert len(x.calls) == calls


async def test_a_passing_failure_is_tried_again_at_the_next_collection_time(
    rt: Runtime, x: FakeX, clock: FakeClock, published: dict[str, Any]
) -> None:
    x.respond(METRICS, error_response("rate_limited"))

    [record] = await _collect(rt)

    assert record["event"] == "metrics_collect_error"
    [hold] = await _holds(rt)
    wait = timedelta(seconds=rt.settings.metrics_refresh_seconds)
    assert hold.retry_at == clock.now() + wait

    # Not at each tick.
    clock.advance(wait - timedelta(seconds=1))
    assert await _collect(rt) == []
    assert await _samples(rt) == []

    clock.advance(1)
    assert await _collect(rt) == []
    assert len(await _samples(rt)) == 1
    assert await _holds(rt) == []
