"""The worker: a tick loop over `PERIODIC_TASKS` (architecture §10.4). Frozen.

Each tick calls every task with the clock's `now`. A task that raises is logged and does not stop
the others (EV-14); a task that is still a stub (`NotImplementedError`) is skipped. The agent task
runs in the background with its own time limit, so a slow or failing agent run never delays
publishing (NFR-8).

The worker is a separate process from the api, so it serves its own Prometheus metrics — items
published and failed, webhook deliveries, agent runs — on `Settings.worker_metrics_port`.

Run with `python -m promotor.worker`.
"""

import asyncio
import signal
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

import structlog
from prometheus_client import start_http_server

from promotor.agent import triggers
from promotor.config import Settings
from promotor.connections import oauth
from promotor.db.session import wait_for_database
from promotor.hosting import expiry
from promotor.metrics import service as metrics
from promotor.observability import REGISTRY, bind_correlation_id, configure_logging
from promotor.proposals import service as proposals
from promotor.publisher import pipeline
from promotor.runtime import Runtime, build_runtime
from promotor.webhooks import outbound

log = structlog.get_logger(__name__)

TaskFn = Callable[[Runtime, datetime], Awaitable[None]]


@dataclass(frozen=True)
class PeriodicTask:
    name: str
    fn: TaskFn
    # Run without blocking the tick, at most one instance at a time, under this time limit.
    background_timeout: Callable[[Settings], float] | None = None


PERIODIC_TASKS: tuple[PeriodicTask, ...] = (
    PeriodicTask("webhooks.outbound.deliver_due", outbound.deliver_due),
    PeriodicTask("publisher.pipeline.run_due", pipeline.run_due),
    PeriodicTask("hosting.expiry.expire_due", expiry.expire_due),
    PeriodicTask("connections.oauth.refresh_due", oauth.refresh_due),
    PeriodicTask("metrics.service.collect_due", metrics.collect_due),
    PeriodicTask("proposals.service.expire_stale", proposals.expire_stale),
    PeriodicTask(
        "agent.triggers.run_due",
        triggers.run_due,
        background_timeout=lambda settings: float(settings.agent_run_timeout_seconds),
    ),
)

_background: dict[str, asyncio.Task[None]] = {}


async def run_task(rt: Runtime, task: PeriodicTask, now: datetime) -> None:
    """Run one task, isolated: whatever it raises is logged, never propagated."""
    bind_correlation_id(task=task.name)
    try:
        if task.background_timeout is None:
            await task.fn(rt, now)
        else:
            await asyncio.wait_for(task.fn(rt, now), task.background_timeout(rt.settings))
    except NotImplementedError:
        log.debug("task_not_implemented", task=task.name)
    except TimeoutError:
        log.error("task_timeout", task=task.name)
    except Exception:
        log.exception("task_failed", task=task.name)
    finally:
        structlog.contextvars.clear_contextvars()


async def tick(rt: Runtime, now: datetime, tasks: tuple[PeriodicTask, ...] | None = None) -> None:
    """One pass over the periodic tasks."""
    for task in PERIODIC_TASKS if tasks is None else tasks:
        if task.background_timeout is None:
            await run_task(rt, task, now)
            continue
        running = _background.get(task.name)
        if running is None or running.done():
            _background[task.name] = asyncio.create_task(run_task(rt, task, now), name=task.name)


async def wait_for_background() -> None:
    """Wait for background tasks started by `tick` to finish (shutdown, and tests)."""
    pending = [task for task in _background.values() if not task.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    _background.clear()
    # A refresh outlives a task that a time limit cancelled: it is not stopped half-way.
    await oauth.wait_for_refreshes()


async def run(rt: Runtime, stop: asyncio.Event) -> None:
    """Tick every `Settings.worker_tick_seconds` until `stop` is set."""
    log.info("worker_started", tick_seconds=rt.settings.worker_tick_seconds)
    while not stop.is_set():
        await tick(rt, rt.clock.now())
        try:
            await asyncio.wait_for(stop.wait(), timeout=rt.settings.worker_tick_seconds)
        except TimeoutError:
            continue
    await wait_for_background()
    log.info("worker_stopped")


def start_metrics_server(settings: Settings) -> Callable[[], None] | None:
    """Serve the worker's metrics (NFR-5) on `Settings.worker_metrics_port`, if it is set.

    Returns a function that stops the server, or None if no port is configured.
    """
    if settings.worker_metrics_port is None:
        return None
    server, thread = start_http_server(settings.worker_metrics_port, registry=REGISTRY)
    log.info("worker_metrics_started", port=server.server_port)

    def stop() -> None:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    return stop


async def main() -> None:
    rt = build_runtime()
    configure_logging(rt.settings)
    stop_metrics = start_metrics_server(rt.settings)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop.set)
    try:
        if rt.engine is not None:
            await wait_for_database(rt.engine)
        await run(rt, stop)
    finally:
        if stop_metrics is not None:
            stop_metrics()
        await rt.aclose()


if __name__ == "__main__":
    asyncio.run(main())
