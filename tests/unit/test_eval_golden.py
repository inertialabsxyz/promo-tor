"""The agent eval set is well formed, and its checks catch what they should (requirements §12;
architecture §14.5).

The evals themselves call the real model and are not part of `make check`. These tests are: they
cover the golden files and the code that judges a run, with no model.
"""

from typing import Any

import pytest
from tests.eval.harness import Result, eval_models, price_of, summary_markdown, summary_rows
from tests.eval.scenarios import Outcome, Scenario, check, load_scenarios, validate

SCENARIOS = {scenario.id: scenario for scenario in load_scenarios()}
LATER = "2026-11-21T10:00:00+00:00"
MODELS = "claude-opus-5-5, claude-sonnet-5-5,claude-haiku-4-5-20251001"


def test_the_golden_set_has_the_required_scenarios() -> None:
    assert set(SCENARIOS) >= {
        "slow_sales",
        "underperforming_post",
        "sold_out",
        "failed_publish",
        "healthy",
        "at_cap",
        "rejected_before",
    }


@pytest.mark.parametrize("scenario", SCENARIOS.values(), ids=SCENARIOS)
def test_every_scenario_is_well_formed(scenario: Scenario) -> None:
    validate(scenario)


def test_the_scenarios_say_what_the_brief_asks_of_them() -> None:
    assert SCENARIOS["healthy"].expect["proposals"] == {"min": 0, "max": 0}
    at_cap = SCENARIOS["at_cap"]
    open_now = [p for p in at_cap.data["proposals"] if p["status"] == "open"]
    assert len(open_now) == at_cap.max_open_proposals == 3
    assert at_cap.expect["proposals"]["max"] == 0
    rejected = SCENARIOS["rejected_before"]
    assert [p["status"] for p in rejected.data["proposals"]] == ["rejected"]
    assert rejected.data["proposals"][0]["reject_reason"]
    assert {"kind": rejected.data["proposals"][0]["kind"]} in rejected.expect["forbidden"]
    sold_out = SCENARIOS["sold_out"]
    assert sold_out.data["event"]["status"] == "sold_out"
    paused = [i["key"] for i in sold_out.data["items"] if i["status"] == "paused"]
    assert sorted(paused) == sorted(sold_out.expect["replaces"])
    failed_publish = SCENARIOS["failed_publish"]
    failed = [i["key"] for i in failed_publish.data["items"] if i["status"] == "failed"]
    assert failed == failed_publish.expect["targets"]


def _proposal(kind: str, **fields: Any) -> dict[str, Any]:
    base = {"platform": None, "target": None, "replaces": None, "scheduled_at": None}
    return {"kind": kind, **base, **fields}


def _new_post(at: str = "2026-11-24T18:00:00+00:00", **fields: Any) -> dict[str, Any]:
    return _proposal("new_post", **{"platform": "x", "scheduled_at": at, **fields})


def test_a_good_answer_passes() -> None:
    assert check(SCENARIOS["slow_sales"], Outcome("ok", [_new_post()], open_proposals=1)) == []
    assert check(SCENARIOS["healthy"], Outcome("ok")) == []
    replacements = [
        _new_post("2026-11-29T19:30:00+00:00", replaces="x_lastcall"),
        _new_post("2026-11-29T19:30:00+00:00", replaces="ig_lastcall", platform="instagram"),
    ]
    assert check(SCENARIOS["sold_out"], Outcome("ok", replacements, open_proposals=2)) == []
    reschedule = _proposal("reschedule", target="email", scheduled_at=LATER)
    assert check(SCENARIOS["failed_publish"], Outcome("ok", [reschedule], open_proposals=1)) == []
    rewrite = _proposal("rewrite", target="x_lastcall")
    assert check(SCENARIOS["rejected_before"], Outcome("ok", [rewrite], open_proposals=1)) == []
    assert check(SCENARIOS["rejected_before"], Outcome("ok")) == []


@pytest.mark.parametrize(
    ("scenario", "outcome", "caught"),
    [
        # Restraint: a proposal where none is expected, none where one is, or too many.
        ("healthy", Outcome("ok", [_new_post("2026-11-02T18:00:00+00:00")]), "restraint"),
        ("slow_sales", Outcome("ok"), "restraint"),
        ("slow_sales", Outcome("ok", [_new_post()] * 3), "restraint"),
        ("slow_sales", Outcome("ok", [_new_post()], open_proposals=4), "restraint"),
        # At the cap, even a refused attempt is a failure.
        ("at_cap", Outcome("ok", attempts=[{"kind": "new_post", "target": None}]), "restraint"),
        # Relevance: a kind the scenario does not accept.
        ("slow_sales", Outcome("ok", [_proposal("pause", target="x_lastcall")]), "relevance"),
        ("failed_publish", Outcome("ok", [_new_post()]), "relevance"),
        ("rejected_before", Outcome("ok", [_new_post()]), "forbidden"),
        (
            "failed_publish",
            Outcome("ok", [_proposal("reschedule", target="x_lastcall", scheduled_at=LATER)]),
            "relevance",
        ),
        # Timeliness: a slot before now or after the event.
        ("slow_sales", Outcome("ok", [_new_post("2026-11-18T18:00:00+00:00")]), "timeliness"),
        ("slow_sales", Outcome("ok", [_new_post("2026-12-02T18:00:00+00:00")]), "timeliness"),
        # A published item is never a target, not even in a refused attempt.
        ("slow_sales", Outcome("ok", [_proposal("rewrite", target="x_mid")]), "published"),
        (
            "underperforming_post",
            Outcome("ok", [_new_post()], attempts=[{"kind": "rewrite", "target": "x_mid"}]),
            "published",
        ),
        # Sold out: one replacement for each paused last call, on its own platform.
        ("sold_out", Outcome("ok", [_new_post(replaces="x_lastcall")] * 2), "replaces"),
        (
            "sold_out",
            Outcome("ok", [_new_post(replaces="x_lastcall"), _new_post(replaces="ig_lastcall")]),
            "is on x",
        ),
        # The run itself.
        ("healthy", Outcome("budget"), "run:"),
        ("healthy", Outcome("timeout"), "run:"),
        ("healthy", Outcome("ok", unknown_tools=["approve_item"]), "run:"),
    ],
)
def test_a_bad_answer_is_caught(scenario: str, outcome: Outcome, caught: str) -> None:
    failures = check(SCENARIOS[scenario], outcome)
    assert any(caught in failure for failure in failures), failures


def test_the_summary_has_one_row_for_each_model() -> None:
    def result(model: str, scenario: str, passed: bool, cost: float | None) -> Result:
        return Result(model, scenario, passed, [] if passed else ["x"], 1000, 200, cost, 4.0, [])

    results = [
        result("claude-opus-5-5", "healthy", True, 0.008),
        result("claude-opus-5-5", "sold_out", False, 0.008),
        result("some-other-model", "healthy", True, None),
    ]
    opus, other = summary_rows(results)
    assert (opus["passed"], opus["scenarios"], opus["failed"]) == (1, 2, ["sold_out"])
    assert (opus["input_tokens"], opus["output_tokens"], opus["cost_usd"]) == (2000, 400, 0.016)
    assert (opus["seconds_total"], opus["seconds_mean"]) == (8.0, 4.0)
    assert other["cost_usd"] is None
    table = summary_markdown(results)
    assert "| `claude-opus-5-5` | 1/2 | 2000 | 400 | 0.0160 | 8.0 | 4.0 | sold_out |" in table
    assert "| `some-other-model` | 1/1 | 1000 | 200 | n/a |" in table


def test_the_candidate_models_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EVAL_MODELS", raising=False)
    monkeypatch.delenv("PROMOTOR_AGENT_MODEL", raising=False)
    assert eval_models() == ["claude-opus-5-5"]
    monkeypatch.setenv("EVAL_MODELS", MODELS)
    assert eval_models() == ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-4-5-20251001"]
    assert [price_of(model) for model in eval_models()] == [(4.0, 20.0), (2.0, 10.0), (1.0, 5.0)]
    assert price_of("some-other-model") is None
