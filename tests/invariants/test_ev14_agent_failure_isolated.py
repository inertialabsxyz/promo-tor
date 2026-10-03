"""EV-14 — Agent failure is isolated.

An agent error, timeout or exhausted budget does not delay or block any approved item's publish
(NFR-8). Each test has an approved item that is due and an agent run that is due in the same
worker tick, with a model that fails in one way. The item must be published when the tick
returns — before the agent run has ended — and the run must end with the matching status.
"""

import asyncio
import time
from datetime import datetime
from typing import Any

import httpx
import pytest
from tests.agenting import add_run, agent_on, agent_runs, list_proposals
from tests.fakes.agent_model import FakeAgentModel
from tests.fakes.clock import FakeClock
from tests.helpers import Org, find_item, get_item
from tests.scheduling import approve_and_publish_now, fake_channel, metric

from promotor import worker
from promotor.agent import runner, triggers
from promotor.agent.model import AgentModelError
from promotor.config import Settings
from promotor.runtime import Runtime
from promotor.schemas.enums import AgentTrigger

READ = [("get_campaign", {})]
# Long enough for a slow machine to start the run before the limit ends it.
RUN_TIMEOUT = 3


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return agent_on(settings, agent_run_timeout_seconds=RUN_TIMEOUT)


async def _due_item_and_due_run(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> dict[str, Any]:
    item = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await add_run(rt, campaign["id"], AgentTrigger.SALES_MILESTONE)
    return item


async def _tick_publishes_before_the_agent_ends(
    client: httpx.AsyncClient, org: Org, rt: Runtime, item: dict[str, Any]
) -> None:
    """One worker tick with the real task list. The item is out when the tick returns."""
    await worker.tick(rt, rt.clock.now())
    assert (await get_item(client, org, item["id"]))["status"] == "published"
    assert len(fake_channel(rt).posts) == 1


async def _run_reached_the_model(rt: Runtime) -> None:
    """Wait until the background run has called the model. No fixed sleep: the run is
    `running` from before its first model call until its time limit."""
    model = rt.agent_model_override
    assert isinstance(model, FakeAgentModel)
    await asyncio.wait_for(model.called.wait(), timeout=RUN_TIMEOUT)


async def _the_run(rt: Runtime) -> Any:
    [run] = [run for run in await agent_runs(rt) if run.trigger == "sales_milestone"]
    return run


async def test_a_model_that_raises_does_not_block_a_due_publish(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    errors = metric("promotor_agent_runs_total", outcome="error")
    rt.agent_model_override = FakeAgentModel(script=[READ, RuntimeError("the model API is down")])
    item = await _due_item_and_due_run(client, org, rt, campaign)
    await _tick_publishes_before_the_agent_ends(client, org, rt, item)
    await worker.wait_for_background()

    run = await _the_run(rt)
    assert run.status == "error"
    assert run.error == "RuntimeError: the model API is down"
    assert (run.input_tokens, run.finished_at is not None) == (100, True)
    assert metric("promotor_agent_runs_total", outcome="error") == errors + 1
    audit = await client.get("/v1/audit", params={"action": "agent.run"}, headers=org.headers)
    assert [entry["detail"]["status"] for entry in audit.json()["entries"]] == ["error"]
    assert await list_proposals(client, org, campaign["id"]) == []


async def test_a_model_that_hangs_does_not_delay_a_due_publish(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    rt.agent_model_override = FakeAgentModel(hang=True)
    item = await _due_item_and_due_run(client, org, rt, campaign)
    started = time.monotonic()
    await _tick_publishes_before_the_agent_ends(client, org, rt, item)
    # The tick did not wait for the run's time limit, and the run is still going.
    assert time.monotonic() - started < RUN_TIMEOUT
    await _run_reached_the_model(rt)
    assert (await _the_run(rt)).status == "running"

    await worker.wait_for_background()
    run = await _the_run(rt)
    assert run.status == "timeout"
    assert run.finished_at is not None


async def test_the_next_tick_publishes_while_a_run_still_hangs(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    rt.agent_model_override = FakeAgentModel(hang=True)
    await add_run(rt, campaign["id"], AgentTrigger.SALES_MILESTONE)
    await worker.tick(rt, rt.clock.now())
    await _run_reached_the_model(rt)
    assert (await _the_run(rt)).status == "running"

    item = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await _tick_publishes_before_the_agent_ends(client, org, rt, item)
    await worker.wait_for_background()
    assert (await _the_run(rt)).status == "timeout"


async def test_a_model_that_exhausts_its_token_budget_does_not_block_a_due_publish(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    rt.settings = rt.settings.model_copy(update={"agent_token_budget": 300})
    # 120 tokens a turn, and it never stops asking for tools.
    model = FakeAgentModel(script=[READ] * 50)
    rt.agent_model_override = model
    item = await _due_item_and_due_run(client, org, rt, campaign)
    await _tick_publishes_before_the_agent_ends(client, org, rt, item)
    await worker.wait_for_background()

    run = await _the_run(rt)
    assert run.status == "budget"
    assert len(model.requests) == 3
    assert (run.input_tokens, run.output_tokens) == (300, 60)


async def test_a_model_that_exhausts_its_turns_does_not_block_a_due_publish(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    rt.settings = rt.settings.model_copy(update={"agent_max_turns": 4})
    model = FakeAgentModel(script=[READ] * 50)
    rt.agent_model_override = model
    item = await _due_item_and_due_run(client, org, rt, campaign)
    await _tick_publishes_before_the_agent_ends(client, org, rt, item)
    await worker.wait_for_background()
    assert (await _the_run(rt)).status == "budget"
    assert len(model.requests) == 4


async def test_a_model_that_cannot_be_built_does_not_block_a_due_publish(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    # No override and no PROMOTOR_ANTHROPIC_API_KEY: building the real model fails.
    assert rt.settings.anthropic_api_key is None
    item = await _due_item_and_due_run(client, org, rt, campaign)
    await _tick_publishes_before_the_agent_ends(client, org, rt, item)
    await worker.wait_for_background()
    run = await _the_run(rt)
    assert run.status == "error"
    assert AgentModelError.__name__ in (run.error or "")


async def test_a_run_never_raises_into_its_caller(
    rt: Runtime, campaign: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    rt.agent_model_override = FakeAgentModel(script=[ValueError("bad response")])
    run_id = await add_run(rt, campaign["id"])
    await runner.run(rt, run_id)
    [run] = await agent_runs(rt)
    assert run.status == "error"

    # Not even when the outcome cannot be recorded.
    async def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("the database is gone")

    monkeypatch.setattr(runner, "_audit", broken)
    rt.agent_model_override = FakeAgentModel()
    await runner.run(rt, await add_run(rt, campaign["id"], AgentTrigger.SOLD_OUT))


async def test_a_failing_trigger_does_not_undo_the_record_of_a_publish(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("the trigger queue is broken")

    monkeypatch.setattr(triggers, "enqueue", broken)
    item = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await worker.tick(rt, rt.clock.now())
    await worker.wait_for_background()
    published = await get_item(client, org, item["id"])
    assert (published["status"], published["published_ref"]) == ("published", "fake-1")
    assert len(fake_channel(rt).posts) == 1


async def test_a_run_left_running_by_a_dead_worker_is_closed(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    rt.agent_model_override = FakeAgentModel()
    run_id = await add_run(rt, campaign["id"], AgentTrigger.SALES_MILESTONE)
    async with rt.sessionmaker() as session, session.begin():
        assert await triggers.claim_due(rt, session, clock.now()) == run_id
    clock.advance(rt.settings.agent_run_timeout_seconds * 2 + 1)
    await triggers.run_due(rt, clock.now())
    run = await _the_run(rt)
    assert (run.status, run.finished_at) == ("timeout", clock.now())
    assert isinstance(run.finished_at, datetime)
    # The runner never recorded this run, so the audit entry every run has is written here.
    audit = await client.get("/v1/audit", params={"action": "agent.run"}, headers=org.headers)
    [entry] = audit.json()["entries"]
    assert (entry["actor_type"], entry["actor_ref"]) == ("agent", str(run_id))
    assert (entry["detail"]["status"], entry["detail"]["lost"]) == ("timeout", True)
    # A later tick does not write it again.
    await triggers.run_due(rt, clock.now())
    audit = await client.get("/v1/audit", params={"action": "agent.run"}, headers=org.headers)
    assert len(audit.json()["entries"]) == 1
