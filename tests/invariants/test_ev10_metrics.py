"""EV-10 — No recipient PII, in metrics intake (D5, NFR-4, FR-15).

No recipient personal data is accepted or stored. A sales report or a channel's metric sample
that carries anything but aggregate integers is rejected whole: nothing of it is stored, and
nothing of it reaches the agent.
"""

from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, text
from tests.agenting import SALES, agent_on, agent_runs, run_agent
from tests.conftest import SignedPost
from tests.helpers import Org, find_item
from tests.scheduling import approve_and_publish_now, fake_channel, tick

from promotor.config import Settings
from promotor.db.models import Base, MetricSample, SalesSnapshot
from promotor.metrics import service as metrics
from promotor.runtime import Runtime

RECIPIENT = "maria.rossi@example.org"
REPORT = {"tickets_sold": 40, "capacity": 100, "as_of": "2026-10-02T09:00:00Z"}


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return agent_on(settings)


async def _stored_text(rt: Runtime) -> str:
    """Every row of every table, as text."""
    dump = []
    async with rt.sessionmaker() as session:
        for table in Base.metadata.sorted_tables:
            rows = await session.execute(text(f'SELECT * FROM "{table.name}"'))
            dump.extend(str(tuple(row)) for row in rows)
    return "\n".join(dump)


async def _count(rt: Runtime, model: Any) -> int:
    async with rt.sessionmaker() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


# --- Sales intake ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"buyers": [RECIPIENT]},
        {"last_purchaser": {"name": "Maria Rossi", "email": RECIPIENT}},
        {"orders": [{"email": RECIPIENT, "tickets": 2}]},
        {"tickets_sold": [RECIPIENT]},
        {"tickets_sold": RECIPIENT},
        {"tickets_sold": {"total": 40, "by_buyer": {RECIPIENT: 2}}},
        {"capacity": {RECIPIENT: 100}},
        {"tickets_sold": 40.5},
        {"tickets_sold": -1},
        {"tickets_sold": 101},
        {"as_of": RECIPIENT},
        {"as_of": "2026-10-02T09:00:00"},
    ],
)
async def test_a_sales_report_that_is_not_aggregate_counts_is_rejected_and_nothing_is_stored(
    signed_post: SignedPost, rt: Runtime, campaign: dict[str, Any], change: dict[str, Any]
) -> None:
    response = await signed_post(SALES, {**REPORT, **change})
    assert response.status_code == 400, response.text
    assert response.json()["error"] == "validation_error"
    assert RECIPIENT not in response.text
    assert await _count(rt, SalesSnapshot) == 0
    assert await agent_runs(rt) == []
    assert RECIPIENT not in await _stored_text(rt)


async def test_a_sales_report_must_be_signed(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], signed_post: Any
) -> None:
    unsigned = await client.post(SALES, json=REPORT, headers=org.headers)
    assert unsigned.status_code == 401
    forged = await signed_post(SALES, REPORT, secret="whsec_" + "0" * 40)
    assert forged.status_code == 401
    assert await _count(rt, SalesSnapshot) == 0


async def test_a_sales_snapshot_holds_two_counts_and_a_time(
    signed_post: SignedPost, rt: Runtime, campaign: dict[str, Any]
) -> None:
    response = await signed_post(SALES, REPORT)
    assert response.status_code == 200, response.text
    assert sorted(response.json()) == ["as_of", "capacity", "id", "tickets_sold"]
    columns = {column.name for column in SalesSnapshot.__table__.columns}
    assert columns == {"id", "event_id", "tickets_sold", "capacity", "as_of", "created_at"}
    async with rt.sessionmaker() as session:
        [row] = (await session.scalars(select(SalesSnapshot))).all()
    assert (row.tickets_sold, row.capacity) == (40, 100)


# --- Channel metrics -------------------------------------------------------------------------


async def _published_post(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> str:
    await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)
    [post] = fake_channel(rt).posts
    return post.result.ref


@pytest.mark.parametrize(
    "sample",
    [
        {"opens": 12, "opened_by": [RECIPIENT]},
        {"opens": 12, "top_clicker": RECIPIENT},
        {"opens": {RECIPIENT: 3}},
        {"recipients": [{"email": RECIPIENT, "opens": 3}]},
        {RECIPIENT: 3, "opens": "many"},
        {"opens": 12, "open_rate": 0.4},
        {"opens": 12, "has_complaints": True},
        {"opens": -1},
        {"opens": None},
        [RECIPIENT],
        RECIPIENT,
    ],
)
async def test_a_metric_sample_with_recipient_level_data_is_rejected_and_nothing_is_stored(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    sample: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ref = await _published_post(client, org, rt, campaign)
    fake_channel(rt).metrics[ref] = sample
    if not isinstance(sample, dict):
        # The fake copies a mapping; hand anything else over as it is.
        from promotor.channels.base import MetricSample as Sample

        async def fetch(published: Any) -> Any:
            return Sample(source="fake", metrics=sample, collected_at=rt.clock.now())

        fake_channel(rt).fetch_metrics = fetch  # type: ignore[method-assign]
    capsys.readouterr()

    await metrics.collect_due(rt, rt.clock.now())

    # The whole sample is refused — the valid counts in it are not kept either.
    assert await _count(rt, MetricSample) == 0
    assert RECIPIENT not in await _stored_text(rt)
    captured = capsys.readouterr()
    assert RECIPIENT not in captured.out + captured.err

    # So the agent is never shown it.
    model, _ = await run_agent(rt, campaign, [[("get_metrics", {})]])
    [item] = model.result_of("get_metrics")["items"]
    assert item["samples"] == []
    assert RECIPIENT not in str(model.requests[-1].messages)


async def test_an_aggregate_sample_is_stored_as_integers(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    ref = await _published_post(client, org, rt, campaign)
    fake_channel(rt).metrics[ref] = {"sent": 200, "opens": 80, "clicks": 12}
    await metrics.collect_due(rt, rt.clock.now())
    async with rt.sessionmaker() as session:
        [row] = (await session.scalars(select(MetricSample))).all()
    assert row.metrics == {"sent": 200, "opens": 80, "clicks": 12}
    assert all(type(value) is int for value in row.metrics.values())
    assert (row.source, row.collected_at) == ("fake", rt.clock.now())
    columns = {column.name for column in MetricSample.__table__.columns}
    assert columns == {"id", "item_id", "source", "metrics", "collected_at"}


async def test_a_failing_channel_does_not_stop_the_other_items(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await approve_and_publish_now(client, org, find_item(campaign, "social", "x", "announce"))
    await tick(rt)
    first, second = fake_channel(rt).posts
    fake_channel(rt).metrics[second.result.ref] = {"views": 9}
    original = fake_channel(rt).fetch_metrics

    async def flaky(published: Any) -> Any:
        if published.ref == first.result.ref:
            raise RuntimeError("the platform is down")
        return await original(published)

    fake_channel(rt).fetch_metrics = flaky  # type: ignore[method-assign]
    await metrics.collect_due(rt, rt.clock.now())
    async with rt.sessionmaker() as session:
        [row] = (await session.scalars(select(MetricSample))).all()
    assert row.metrics == {"views": 9}


# --- The rule itself -------------------------------------------------------------------------


def test_aggregate_integers_accepts_counts_and_nothing_else() -> None:
    assert metrics.aggregate_integers({"views": 0, "likes": 12}) == {"views": 0, "likes": 12}
    assert metrics.aggregate_integers({}) == {}
    for bad in (
        {"views": "12"},
        {"views": 1.0},
        {"views": True},
        {"views": [1]},
        {"views": {"total": 1}},
        {"views": None},
        {"views": -3},
        {"views": 10**13},
        {"": 1},
        {1: 1},
        {"x" * 101: 1},
        [("views", 1)],
        "views=1",
        None,
    ):
        with pytest.raises(metrics.InvalidMetrics):
            metrics.aggregate_integers(bad)
