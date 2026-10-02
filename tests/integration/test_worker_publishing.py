"""The worker loop with the publish pipeline in it (architecture §10.4)."""

from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.helpers import Org, find_item, get_item
from tests.scheduling import approve_and_publish_now, fake_channel, fake_only

from promotor import worker
from promotor.config import Settings
from promotor.publisher import pipeline
from promotor.runtime import Runtime
from promotor.worker import PERIODIC_TASKS, PeriodicTask


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return fake_only(settings)


async def test_a_tick_publishes_what_is_due_and_the_next_tells_the_host(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
) -> None:
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    # The real task list: the tasks of later phases are still stubs, and are skipped.
    await worker.tick(rt, clock.now())
    await worker.wait_for_background()
    assert (await get_item(client, org, email["id"]))["status"] == "published"
    assert len(fake_channel(rt).posts) == 1

    clock.advance(timedelta(seconds=rt.settings.worker_tick_seconds))
    await worker.tick(rt, clock.now())
    await worker.wait_for_background()
    [notification] = host.of_type("item.published")
    assert notification["data"]["item_id"] == email["id"]


async def test_a_failing_task_does_not_stop_the_publish_pipeline(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    ran: list[str] = []

    async def broken(rt: Runtime, now: datetime) -> None:
        ran.append("broken")
        raise RuntimeError("this task always fails")

    async def after(rt: Runtime, now: datetime) -> None:
        ran.append("after")

    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    tasks = (
        PeriodicTask("broken", broken),
        PeriodicTask("publisher.pipeline.run_due", pipeline.run_due),
        PeriodicTask("after", after),
    )
    await worker.tick(rt, clock.now(), tasks)
    assert ran == ["broken", "after"]
    assert (await get_item(client, org, email["id"]))["status"] == "published"


async def test_a_failing_publish_pipeline_does_not_stop_the_other_tasks(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[str] = []

    async def broken_recovery(rt: Runtime, now: datetime) -> None:
        raise RuntimeError("the database went away")

    async def after(rt: Runtime, now: datetime) -> None:
        ran.append("after")

    monkeypatch.setattr(pipeline, "recover_stuck", broken_recovery)
    await worker.tick(
        rt,
        clock.now(),
        (
            PeriodicTask("publisher.pipeline.run_due", pipeline.run_due),
            PeriodicTask("after", after),
        ),
    )
    assert ran == ["after"]


def test_the_pipeline_is_a_periodic_task_and_no_longer_a_stub() -> None:
    [task] = [task for task in PERIODIC_TASKS if task.name == "publisher.pipeline.run_due"]
    assert task.fn is pipeline.run_due
    # It blocks the tick rather than running in the background: only the agent does that.
    assert task.background_timeout is None
