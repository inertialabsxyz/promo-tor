"""The worker's tick loop (architecture §10.4)."""

import asyncio
import socket
import urllib.request
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from tests.fakes.clock import FakeClock

from promotor import observability, worker
from promotor.config import Settings
from promotor.runtime import Runtime
from promotor.worker import PERIODIC_TASKS, PeriodicTask

NOW = datetime(2026, 10, 2, 9, 0, tzinfo=UTC)


@pytest.fixture
def rt() -> Runtime:
    return Runtime(
        settings=Settings(_env_file=None),  # type: ignore[call-arg]
        clock=FakeClock(),
        sessionmaker=cast(Any, None),
        http=cast(Any, None),
    )


def test_periodic_tasks_are_the_seven_in_the_architecture_in_order() -> None:
    assert [task.name for task in PERIODIC_TASKS] == [
        "webhooks.outbound.deliver_due",
        "publisher.pipeline.run_due",
        "hosting.expiry.expire_due",
        "connections.oauth.refresh_due",
        "metrics.service.collect_due",
        "proposals.service.expire_stale",
        "agent.triggers.run_due",
    ]
    for task in PERIODIC_TASKS:
        module, function = task.name.rsplit(".", 1)
        assert task.fn.__module__ == f"promotor.{module}"
        assert task.fn.__name__ == function
    # Only the agent runs in the background, under its own time limit (NFR-8).
    assert [task.name for task in PERIODIC_TASKS if task.background_timeout] == [
        "agent.triggers.run_due"
    ]


async def test_each_task_is_called_with_the_runtime_and_now(rt: Runtime) -> None:
    calls: list[tuple[str, Runtime, datetime]] = []

    def task(name: str) -> PeriodicTask:
        async def fn(runtime: Runtime, now: datetime) -> None:
            calls.append((name, runtime, now))

        return PeriodicTask(name, fn)

    await worker.tick(rt, NOW, (task("a"), task("b")))
    assert calls == [("a", rt, NOW), ("b", rt, NOW)]


async def test_a_task_that_raises_does_not_stop_the_others(rt: Runtime) -> None:
    ran: list[str] = []

    async def boom(runtime: Runtime, now: datetime) -> None:
        raise RuntimeError("agent exploded")

    async def stub(runtime: Runtime, now: datetime) -> None:
        raise NotImplementedError("Phase A.2")

    async def ok(runtime: Runtime, now: datetime) -> None:
        ran.append("ok")

    await worker.tick(
        rt, NOW, (PeriodicTask("boom", boom), PeriodicTask("stub", stub), PeriodicTask("ok", ok))
    )
    assert ran == ["ok"]


async def test_a_tick_over_the_real_task_list_survives_every_stub(rt: Runtime) -> None:
    # Every task but webhook delivery is a later phase's stub; delivery fails here because this
    # runtime has no database. Neither stops the tick.
    await worker.tick(rt, NOW)
    await worker.wait_for_background()


async def test_a_background_task_does_not_block_the_tick_and_is_time_limited(rt: Runtime) -> None:
    started = asyncio.Event()
    ran: list[str] = []

    async def slow(runtime: Runtime, now: datetime) -> None:
        ran.append("slow")
        started.set()
        await asyncio.sleep(60)

    async def publish(runtime: Runtime, now: datetime) -> None:
        ran.append("publish")

    tasks = (
        PeriodicTask("slow-agent", slow, background_timeout=lambda settings: 0.05),
        PeriodicTask("publish", publish),
    )
    await asyncio.wait_for(worker.tick(rt, NOW, tasks), timeout=1)
    await started.wait()
    assert ran == ["publish", "slow"]
    # A second tick does not start a second copy while the first is still running.
    await worker.tick(rt, NOW, tasks)
    assert ran == ["publish", "slow", "publish"]
    await asyncio.wait_for(worker.wait_for_background(), timeout=1)


def test_the_worker_serves_its_own_metrics_when_a_port_is_set(rt: Runtime) -> None:
    assert worker.start_metrics_server(rt.settings) is None

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    rt.settings.worker_metrics_port = port
    observability.WEBHOOK_DELIVERIES.labels(outcome="delivered").inc()
    stop = worker.start_metrics_server(rt.settings)
    assert stop is not None
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as response:
            body = response.read().decode()
    finally:
        stop()
    # The same registry the worker's tasks increment.
    assert 'promotor_webhook_deliveries_total{outcome="delivered"}' in body
    assert "promotor_items_published_total" in body
    with pytest.raises(OSError):
        urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=1)


async def test_run_ticks_until_stopped(rt: Runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    rt.settings.worker_tick_seconds = 0.01
    ticks: list[datetime] = []
    stop = asyncio.Event()

    async def fake_tick(runtime: Runtime, now: datetime) -> None:
        ticks.append(now)
        if len(ticks) == 3:
            stop.set()

    monkeypatch.setattr(worker, "tick", fake_tick)
    await asyncio.wait_for(worker.run(rt, stop), timeout=2)
    assert len(ticks) == 3
