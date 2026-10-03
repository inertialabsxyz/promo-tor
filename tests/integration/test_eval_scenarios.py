"""The golden scenarios work against the real services (architecture §14.5).

The evals call the real model, so `make check` does not run them. This module does what it can
without one: it seeds each scenario and runs it with the scripted fake model, to prove that the
scenario loads, that the tools read it, and that the answer the scenario expects is one the
service takes. An eval can then fail only because of what the model chose.
"""

from typing import Any

import pytest
from tests.agenting import agent_on
from tests.eval.harness import EvalPromoKit, outcome_of
from tests.eval.scenarios import Scenario, Seeded, check, load_scenarios, seed
from tests.fakes.agent_model import FakeAgentModel
from tests.fakes.clock import FakeClock
from tests.fakes.promokit import FakePromoKit
from tests.helpers import Org

from promotor.agent import runner, tools
from promotor.agent.model import ModelTurn, ToolCall
from promotor.config import Settings
from promotor.runtime import Runtime

SCENARIOS = {scenario.id: scenario for scenario in load_scenarios()}
WHY = {"rationale": "The numbers in the tool results show it.", "evidence": {"tickets_sold": 36}}


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return agent_on(settings)


@pytest.fixture
def promokit() -> FakePromoKit:
    return EvalPromoKit()


def _candidate(results: list[dict[str, Any]], platform: str, variant: str) -> str:
    for entry in [r for r in results if "candidates" in r][-1]["candidates"]:
        if (entry["platform"], entry["variant"]) == (platform, variant):
            found: str = entry["candidate_id"]
            return found
    raise AssertionError(f"no {platform}/{variant} candidate")


def _good_answer(scenario: Scenario, seeded: Seeded) -> list[Any]:
    """A script for the answer the scenario expects."""
    regenerate = [("regenerate_content", {"asset": "social", "tweak_hint": "Tickets are on sale"})]
    if scenario.id == "sold_out":
        return [
            regenerate,
            lambda results: [
                (
                    "create_proposal",
                    {
                        "kind": "new_post",
                        "candidate_id": _candidate(results, platform, "lastcall"),
                        "replaces_item_id": str(seeded.items[key]),
                        "scheduled_at": "2026-11-29T19:30:00+00:00",
                        **WHY,
                    },
                )
                for key, platform in (("x_lastcall", "x"), ("ig_lastcall", "instagram"))
            ],
        ]
    if scenario.id == "failed_publish":
        call = {
            "kind": "reschedule",
            "target_item_id": str(seeded.items["email"]),
            "scheduled_at": "2026-11-21T10:00:00+00:00",
            **WHY,
        }
        return [[("create_proposal", call)]]
    if scenario.id == "rejected_before":
        return [
            regenerate,
            lambda results: [
                (
                    "create_proposal",
                    {
                        "kind": "rewrite",
                        "target_item_id": str(seeded.items["x_lastcall"]),
                        "candidate_id": _candidate(results, "x", "lastcall"),
                        **WHY,
                    },
                )
            ],
        ]
    if scenario.expect["proposals"]["min"] == 0:
        return []
    return [
        regenerate,
        lambda results: [
            (
                "create_proposal",
                {
                    "kind": "new_post",
                    "candidate_id": _candidate(results, "x", "mid"),
                    "scheduled_at": "2026-11-24T18:00:00+00:00",
                    **WHY,
                },
            )
        ],
    ]


def _turns(model: FakeAgentModel) -> list[ModelTurn]:
    """The tool calls the fake made, as the eval harness reads them from the real model."""
    calls = [
        ToolCall(block["id"], block["name"], block["input"])
        for message in (model.requests[-1].messages if model.requests else [])
        if message["role"] == "assistant"
        for block in message["content"]
        if block["type"] == "tool_use"
    ]
    return [ModelTurn("", tuple(calls))]


async def _run(
    rt: Runtime, org: Org, clock: FakeClock, scenario: Scenario, script: list[Any] | None = None
) -> tuple[FakeAgentModel, Seeded]:
    rt.settings = rt.settings.model_copy(
        update={"agent_max_open_proposals": scenario.max_open_proposals}
    )
    clock.set(scenario.now)
    seeded = await seed(rt, org.id, scenario)
    read = [[(name, {}) for name in tools.READ_TOOLS]]
    model = FakeAgentModel(
        script=read + (_good_answer(scenario, seeded) if script is None else script)
    )
    rt.agent_model_override = model
    await runner.run(rt, seeded.run_id)
    return model, seeded


@pytest.mark.parametrize("scenario", SCENARIOS.values(), ids=SCENARIOS)
async def test_the_tools_read_the_scenario(
    rt: Runtime, org: Org, clock: FakeClock, scenario: Scenario
) -> None:
    model, seeded = await _run(rt, org, clock, scenario, script=[])
    data = scenario.data
    campaign = model.result_of("get_campaign")
    assert campaign["now"] == scenario.now.isoformat()
    assert campaign["event_status"] == data["event"].get("status", "active")
    assert campaign["event"]["eventDate"] == data["event"]["eventDate"]
    assert "status" not in campaign["event"]
    assert {item["item_id"] for item in campaign["items"]} == {
        str(i) for i in seeded.items.values()
    }
    statuses = {seeded.key_of(i["item_id"]): i["status"] for i in campaign["items"]}
    assert statuses == {item["key"]: item["status"] for item in data["items"]}
    open_now = [p for p in data.get("proposals", []) if p["status"] == "open"]
    assert campaign["open_proposals"] == len(open_now)
    assert campaign["max_open_proposals"] == scenario.max_open_proposals

    sales = model.result_of("get_sales_pace")["snapshots"]
    assert [s["tickets_sold"] for s in sales] == [s["tickets_sold"] for s in data.get("sales", [])]
    measured = {
        seeded.key_of(item["item_id"]): len(item["samples"])
        for item in model.result_of("get_metrics")["items"]
    }
    for sample in data.get("metrics", []):
        assert measured[sample["item"]] >= 1
    history = model.result_of("get_proposal_history")
    assert len(history["proposals"]) == len(data.get("proposals", []))
    reasons = [p["reject_reason"] for p in data.get("proposals", []) if p.get("reject_reason")]
    assert [entry["reason"] for entry in history["organisation_rejections"]] == reasons
    for reason in reasons:
        assert reason in model.requests[0].system
    failed = [i["key"] for i in data["items"] if i["status"] == "failed"]
    schedule = {seeded.key_of(i["item_id"]): i for i in model.result_of("get_schedule")["items"]}
    assert all(schedule[key]["failure_code"] == "missed_slot" for key in failed)

    # A run that raises nothing passes exactly the scenarios that accept no proposal.
    outcome = await outcome_of(rt, seeded, _turns(model))
    assert outcome.run_status == "ok"
    assert (check(scenario, outcome) == []) == (scenario.expect["proposals"]["min"] == 0)


@pytest.mark.parametrize("scenario", SCENARIOS.values(), ids=SCENARIOS)
async def test_the_expected_answer_is_one_the_service_takes(
    rt: Runtime, org: Org, clock: FakeClock, scenario: Scenario
) -> None:
    model, seeded = await _run(rt, org, clock, scenario)
    refused = [result for result in model.tool_results() if "error" in result]
    assert refused == []
    outcome = await outcome_of(rt, seeded, _turns(model))
    assert check(scenario, outcome) == []
    assert len(outcome.proposals) >= scenario.expect["proposals"]["min"]


async def test_at_the_cap_the_service_refuses_and_the_check_counts_the_attempt(
    rt: Runtime, org: Org, clock: FakeClock
) -> None:
    scenario = SCENARIOS["at_cap"]
    call = {
        "kind": "pause",
        "target_item_id": "00000000-0000-0000-0000-000000000000",
        **WHY,
    }
    model, seeded = await _run(rt, org, clock, scenario, script=[[("create_proposal", call)]])
    assert model.result_of("create_proposal")["error"] == "proposal_cap_reached"
    outcome = await outcome_of(rt, seeded, _turns(model))
    assert (outcome.proposals, len(outcome.attempts), outcome.open_proposals) == ([], 1, 3)
    assert any("restraint" in failure for failure in check(scenario, outcome))
