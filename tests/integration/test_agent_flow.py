"""The campaign agent end to end, with the scripted fake model (FR-15 to FR-19; architecture §14).

From a trigger to a run, from a run to a proposal, and from an accepted proposal to a published
post — through the worker, the public API and the fake channel.
"""

from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from tests.agenting import (
    CHANGES,
    SALES,
    accept,
    agent_on,
    agent_runs,
    get_campaign,
    list_proposals,
    propose,
    reject,
    run_agent,
)
from tests.conftest import SignedPost
from tests.fakes.agent_model import FakeAgentModel
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.helpers import Org, approve, find_item, get_item, make_org
from tests.scheduling import approve_and_publish_now, fake_channel, metric, set_slot, tick

from promotor import worker
from promotor.config import Settings
from promotor.db.models import MetricSample
from promotor.metrics import service as metrics
from promotor.runtime import Runtime
from promotor.schemas.enums import AgentTrigger, ProposalKind


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return agent_on(settings, agent_input_price_per_mtok=4.0, agent_output_price_per_mtok=20.0)


def candidate(results: list[dict[str, Any]], platform: str, variant: str) -> str:
    """The ID of the candidate for this platform and variant in the latest regenerate result."""
    regenerated = [result for result in results if "candidates" in result][-1]
    for entry in regenerated["candidates"]:
        if entry["platform"] == platform and entry["variant"] == variant:
            found: str = entry["candidate_id"]
            return found
    raise AssertionError(f"no {platform}/{variant} candidate")


async def worker_tick(rt: Runtime) -> None:
    await worker.tick(rt, rt.clock.now())
    await worker.wait_for_background()


def sales(sold: int, at: str = "2026-10-02T09:00:00Z") -> dict[str, Any]:
    return {"tickets_sold": sold, "capacity": 100, "as_of": at}


# --- Triggers (architecture §14.2) -----------------------------------------------------------


async def test_a_sales_report_is_stored_and_a_crossed_milestone_queues_one_run(
    rt: Runtime, campaign: dict[str, Any], signed_post: SignedPost
) -> None:
    below = await signed_post(SALES, sales(40))
    assert below.status_code == 200, below.text
    assert below.json()["tickets_sold"] == 40
    assert await agent_runs(rt) == []

    await signed_post(SALES, sales(55, "2026-10-02T10:00:00Z"))
    [run] = await agent_runs(rt)
    assert (run.trigger, run.status, str(run.campaign_id)) == (
        "sales_milestone",
        "pending",
        campaign["id"],
    )
    assert run.not_before == rt.clock.now()

    # A second milestone while the run is still pending queues nothing more; neither does a
    # report that crosses no threshold, nor one older than the latest.
    await signed_post(SALES, sales(80, "2026-10-02T11:00:00Z"))
    await signed_post(SALES, sales(82, "2026-10-02T12:00:00Z"))
    await signed_post(SALES, sales(95, "2026-10-01T12:00:00Z"))
    assert len(await agent_runs(rt)) == 1


async def test_a_sales_report_for_an_unknown_event_is_a_404(signed_post: SignedPost) -> None:
    response = await signed_post("/v1/events/evt-none/sales", sales(40))
    assert response.status_code == 404
    assert response.json()["error"] == "event_not_found"


async def test_a_sold_out_event_queues_one_run(
    rt: Runtime, campaign: dict[str, Any], signed_post: SignedPost
) -> None:
    for delivery in ("d-1", "d-2"):
        await signed_post(CHANGES, {"delivery_id": delivery, "type": "sold_out"})
    [run] = await agent_runs(rt)
    assert (run.trigger, run.status) == ("sold_out", "pending")


async def test_a_published_item_queues_one_review_after_the_delay(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await approve_and_publish_now(client, org, find_item(campaign, "social", "x", "announce"))
    await tick(rt)
    [run] = await agent_runs(rt)
    assert (run.trigger, run.status) == ("post_published", "pending")
    delay = timedelta(seconds=rt.settings.agent_post_review_delay_seconds)
    assert run.not_before == clock.now() + delay


async def test_a_failed_item_queues_one_run(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    await approve_and_publish_now(client, org, find_item(campaign, "email"))
    fake_channel(rt).fail_permanent()
    await tick(rt)
    [run] = await agent_runs(rt)
    assert (run.trigger, run.status) == ("publish_failed", "pending")


async def test_each_active_campaign_gets_one_scheduled_run_per_interval(
    rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    rt.agent_model_override = FakeAgentModel()
    interval = timedelta(seconds=rt.settings.agent_run_interval_seconds)
    await worker_tick(rt)
    await worker_tick(rt)
    [run] = await agent_runs(rt)
    assert (run.trigger, run.status) == ("scheduled", "pending")
    assert run.not_before == clock.now() + interval

    clock.advance(interval)
    await worker_tick(rt)
    # The next tick queues the run after this one.
    await worker_tick(rt)
    first, second = await agent_runs(rt)
    assert (first.status, second.status) == ("ok", "pending")
    assert second.not_before == clock.now() + interval


async def test_a_cancelled_or_finished_event_gets_no_scheduled_run(
    rt: Runtime, campaign: dict[str, Any], clock: FakeClock, signed_post: SignedPost
) -> None:
    clock.advance(timedelta(days=90))  # the event was on 1 December
    await worker_tick(rt)
    assert await agent_runs(rt) == []


async def test_only_one_run_starts_in_a_tick(
    rt: Runtime, campaign: dict[str, Any], signed_post: SignedPost
) -> None:
    rt.agent_model_override = FakeAgentModel()
    await signed_post(SALES, sales(55))
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "sold_out"})
    await worker_tick(rt)
    statuses = sorted(run.status for run in await agent_runs(rt) if run.trigger != "scheduled")
    assert statuses == ["ok", "pending"]
    await worker_tick(rt)
    assert all(run.status == "ok" for run in await agent_runs(rt) if run.trigger != "scheduled")


# --- A run (architecture §14.3) ---------------------------------------------------------------


async def test_a_run_that_raises_no_proposal_is_ok_and_is_recorded(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    before = metric("promotor_agent_runs_total", outcome="ok")
    tokens = metric("promotor_agent_tokens_total", direction="input")
    model, run = await run_agent(
        rt, campaign, [[("get_campaign", {}), ("get_sales_pace", {})], "The campaign is on track."]
    )
    assert (run.status, run.error) == ("ok", None)
    assert (run.input_tokens, run.output_tokens, run.model) == (200, 40, "claude-opus-5-5")
    assert float(run.cost_usd or 0) == pytest.approx(200 * 4 / 1e6 + 40 * 20 / 1e6)
    assert run.finished_at is not None
    assert await list_proposals(client, org, campaign["id"]) == []
    assert metric("promotor_agent_runs_total", outcome="ok") == before + 1
    assert metric("promotor_agent_tokens_total", direction="input") == tokens + 200

    # The audit trail has the run, made by the agent (FR-14).
    audit = await client.get("/v1/audit", params={"action": "agent.run"}, headers=org.headers)
    [entry] = audit.json()["entries"]
    assert (entry["actor_type"], entry["actor_ref"]) == ("agent", str(run.id))
    assert entry["detail"] == {
        "trigger": "scheduled",
        "status": "ok",
        "model": "claude-opus-5-5",
        "turns": 2,
        "input_tokens": 200,
        "output_tokens": 40,
        "cost_usd": "0.001600",
        "proposals": 0,
    }

    # The model was offered exactly the seven tools, and told what the run is for.
    request = model.requests[0]
    assert [tool.name for tool in request.tools] == [
        "get_campaign",
        "get_schedule",
        "get_metrics",
        "get_sales_pace",
        "get_proposal_history",
        "regenerate_content",
        "create_proposal",
    ]
    assert campaign["id"] in request.messages[0]["content"]
    assert model.result_of("get_campaign")["event"]["title"] == "Midsummer Jazz Night"


async def test_the_read_tools_give_the_schedule_the_metrics_and_the_sales_pace(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    signed_post: SignedPost,
) -> None:
    announce = await approve_and_publish_now(
        client, org, find_item(campaign, "social", "x", "announce")
    )
    await tick(rt)
    [post] = fake_channel(rt).posts
    fake_channel(rt).metrics[post.result.ref] = {"views": 120, "likes": 4}
    await metrics.collect_due(rt, clock.now())
    await signed_post(SALES, sales(30))

    model, _ = await run_agent(
        rt, campaign, [[("get_schedule", {}), ("get_metrics", {}), ("get_sales_pace", {})]]
    )
    schedule = {item["item_id"]: item for item in model.result_of("get_schedule")["items"]}
    assert schedule[announce["id"]]["status"] == "published"
    assert schedule[announce["id"]]["published_at"] == clock.now().isoformat()
    [measured] = model.result_of("get_metrics")["items"]
    assert measured["item_id"] == announce["id"]
    assert [sample["metrics"] for sample in measured["samples"]] == [{"views": 120, "likes": 4}]
    [pace] = model.result_of("get_sales_pace")["snapshots"]
    assert (pace["tickets_sold"], pace["capacity"], pace["fraction_sold"]) == (30, 100, 0.3)


# --- From a milestone to a published post ----------------------------------------------------


async def test_a_sales_milestone_becomes_a_proposal_and_an_accepted_proposal_is_published(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
    signed_post: SignedPost,
) -> None:
    slot = clock.now() + timedelta(days=3)
    rt.agent_model_override = FakeAgentModel(
        script=[
            [("get_campaign", {}), ("get_sales_pace", {}), ("get_proposal_history", {})],
            [("regenerate_content", {"asset": "social", "tweak_hint": "Half the seats are gone"})],
            lambda results: [
                (
                    "create_proposal",
                    {
                        "kind": "new_post",
                        "rationale": "Sales crossed 50% with eight weeks left.",
                        "evidence": {"tickets_sold": 55, "capacity": 100},
                        "candidate_id": candidate(results, "x", "mid"),
                        "scheduled_at": slot.isoformat(),
                    },
                )
            ],
            "Raised one proposal.",
        ]
    )
    await signed_post(SALES, sales(55))
    await worker_tick(rt)

    [proposal] = await list_proposals(client, org, campaign["id"], status="open")
    assert proposal["kind"] == "new_post"
    assert proposal["platform"] == "x"
    assert proposal["proposed_content"] == {"text": "mid post for x (v2) [Half the seats are gone]"}
    assert proposal["evidence"] == {"tickets_sold": 55, "capacity": 100}
    assert proposal["rationale"] == "Sales crossed 50% with eight weeks left."
    # Nothing was added to the campaign: the proposal is all there is.
    assert len((await get_campaign(client, org, campaign["id"]))["items"]) == len(campaign["items"])

    # The host is told, with IDs only.
    await worker_tick(rt)
    [created] = host.of_type("proposal.created")
    assert created["data"]["proposal_id"] == proposal["id"]
    assert "proposed_content" not in created["data"]

    accepted = await accept(
        client, org, proposal["id"], content_hash=proposal["proposed_content_hash"]
    )
    assert accepted.status_code == 200, accepted.text
    body = accepted.json()
    assert (body["status"], body["decided_by"]) == ("accepted", "staff-42")
    item = await get_item(client, org, body["target_item_id"])
    assert (item["status"], item["variant"], item["origin"]) == ("scheduled", "extra", "proposal")
    assert item["approval"]["valid"] is True

    await tick(rt)
    assert fake_channel(rt).calls == []
    clock.set(slot)
    await tick(rt)
    [post] = fake_channel(rt).posts
    assert post.content == proposal["proposed_content"]
    assert (await get_item(client, org, item["id"]))["status"] == "published"


# --- Sold out (FR-19) -------------------------------------------------------------------------


async def test_accepting_the_sold_out_replacement_cancels_the_paused_last_call(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    signed_post: SignedPost,
) -> None:
    lastcall = await approve(client, org, find_item(campaign, "social", "x", "lastcall"))
    assert lastcall["status"] == "scheduled"
    rt.agent_model_override = FakeAgentModel(
        script=[
            [("get_campaign", {}), ("get_schedule", {})],
            [("regenerate_content", {"asset": "social", "tweak_hint": "Sold out: waiting list"})],
            lambda results: [
                (
                    "create_proposal",
                    {
                        "kind": "new_post",
                        "rationale": "The event sold out; the last call must not go out.",
                        "evidence": {"event_status": "sold_out"},
                        "candidate_id": candidate(results, "x", "lastcall"),
                        "replaces_item_id": lastcall["id"],
                        "scheduled_at": lastcall["scheduled_at"],
                    },
                )
            ],
        ]
    )
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "sold_out"})
    assert (await get_item(client, org, lastcall["id"]))["status"] == "paused"
    await worker_tick(rt)

    [proposal] = await list_proposals(client, org, campaign["id"])
    assert (proposal["status"], proposal["event_status"]) == ("open", "sold_out")
    assert proposal["replaces_item_id"] == lastcall["id"]
    # The sell-out that caused the replacement does not expire it.
    await worker_tick(rt)
    assert (await list_proposals(client, org, campaign["id"]))[0]["status"] == "open"

    accepted = await accept(
        client, org, proposal["id"], content_hash=proposal["proposed_content_hash"]
    )
    assert accepted.status_code == 200, accepted.text
    replacement = await get_item(client, org, accepted.json()["target_item_id"])
    assert (replacement["status"], replacement["replaces_item_id"]) == ("scheduled", lastcall["id"])
    assert (await get_item(client, org, lastcall["id"]))["status"] == "cancelled"

    clock.set(datetime.fromisoformat(lastcall["scheduled_at"]))
    await tick(rt)
    assert [post.content["text"] for post in fake_channel(rt).posts] == [
        "lastcall post for x (v2) [Sold out: waiting list]"
    ]


# --- Rejection reasons (FR-18) ---------------------------------------------------------------


async def test_a_rejection_reason_is_in_the_next_runs_tool_results_and_prompt(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    mid = find_item(campaign, "social", "x", "mid")
    await run_agent(
        rt,
        campaign,
        [
            [
                (
                    "create_proposal",
                    {
                        "kind": "reschedule",
                        "rationale": "An earlier post would reach more people.",
                        "evidence": {},
                        "target_item_id": mid["id"],
                        "scheduled_at": (clock.now() + timedelta(days=2)).isoformat(),
                    },
                )
            ]
        ],
    )
    [proposal] = await list_proposals(client, org, campaign["id"])
    reason = "We never post on a Sunday."
    rejected = await reject(client, org, proposal["id"], reason)
    assert rejected.status_code == 200, rejected.text
    assert (rejected.json()["status"], rejected.json()["reject_reason"]) == ("rejected", reason)

    model, _ = await run_agent(rt, campaign, [[("get_proposal_history", {})]])
    history = model.result_of("get_proposal_history")
    assert [entry["reject_reason"] for entry in history["proposals"]] == [reason]
    assert [entry["reason"] for entry in history["organisation_rejections"]] == [reason]
    assert reason in model.requests[0].system

    audit = await client.get(
        "/v1/audit", params={"action": "proposal.rejected"}, headers=org.headers
    )
    [entry] = audit.json()["entries"]
    assert (entry["actor_type"], entry["actor_ref"]) == ("staff", "staff-42")
    assert reason not in str(entry)


async def test_another_organisations_rejections_are_not_shown(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    other = await make_org(rt, "Other centre")
    created = await client.post(
        "/v1/campaigns",
        json={"event": {**campaign["event"], "host_event_ref": "evt-1001"}},
        headers=other.headers,
    )
    assert created.status_code == 201, created.text
    theirs = created.json()
    proposal = await propose(
        rt,
        theirs,
        kind=ProposalKind.RESCHEDULE,
        target_item_id=find_item(theirs, "social", "x", "mid")["id"],
        proposed_scheduled_at=clock.now() + timedelta(days=2),
    )
    await reject(client, other, proposal["id"], "Their own reason")
    # Our key cannot read or review their proposal.
    assert (
        await client.get(f"/v1/proposals/{proposal['id']}", headers=org.headers)
    ).status_code == 404
    assert (await reject(client, org, proposal["id"], "x")).status_code == 404

    model, _ = await run_agent(rt, campaign, [[("get_proposal_history", {})]])
    assert model.result_of("get_proposal_history")["organisation_rejections"] == []
    assert "Their own reason" not in model.requests[0].system


# --- Metrics collection (architecture §14.1) -------------------------------------------------


async def test_metrics_are_collected_once_per_refresh_inside_the_window(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)
    [post] = fake_channel(rt).posts
    fake_channel(rt).metrics[post.result.ref] = {"opens": 10}

    async def samples() -> list[dict[str, Any]]:
        async with rt.sessionmaker() as session:
            rows = await session.scalars(select(MetricSample).order_by(MetricSample.collected_at))
            return [row.metrics for row in rows]

    await metrics.collect_due(rt, clock.now())
    await metrics.collect_due(rt, clock.now())
    assert await samples() == [{"opens": 10}]

    fake_channel(rt).metrics[post.result.ref] = {"opens": 25}
    clock.advance(rt.settings.metrics_refresh_seconds)
    await metrics.collect_due(rt, clock.now())
    assert await samples() == [{"opens": 10}, {"opens": 25}]

    # Past the window, the item is left alone.
    clock.advance(timedelta(days=rt.settings.metrics_window_days))
    await metrics.collect_due(rt, clock.now())
    assert len(await samples()) == 2


async def test_set_slot_is_not_needed_for_a_pause_proposal(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    email = await approve(client, org, find_item(campaign, "email"))
    await set_slot(client, org, email["id"], clock.now() + timedelta(days=1))
    proposal = await propose(rt, campaign, kind=ProposalKind.PAUSE, target_item_id=email["id"])
    assert (await accept(client, org, proposal["id"])).status_code == 200
    paused = await get_item(client, org, email["id"])
    assert (paused["status"], paused["paused_from"]) == ("paused", "scheduled")
    assert paused["approval"]["valid"] is True


async def test_trigger_names_are_the_five_in_the_architecture() -> None:
    assert [trigger.value for trigger in AgentTrigger] == [
        "scheduled",
        "post_published",
        "sales_milestone",
        "sold_out",
        "publish_failed",
    ]
