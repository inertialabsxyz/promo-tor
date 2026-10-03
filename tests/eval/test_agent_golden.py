"""The agent evals: every golden scenario through the real model (requirements §12;
architecture §14.5).

One test per model in `EVAL_MODELS` and per scenario in `tests/eval/golden/`. The run is the
production one — `agent.runner.run` with the production prompt and tools — against the real
`AnthropicAgentModel`, with promo-kit faked and the clock set to the scenario's time. Every
assertion is in `scenarios.check`: no model and no person judges the result.
"""

from promotor.agent import runner
from promotor.agent.model import AnthropicAgentModel
from promotor.runtime import Runtime
from tests.eval.harness import (
    RESULTS,
    RecordingModel,
    Result,
    outcome_of,
    price_of,
    temperature_of,
)
from tests.eval.scenarios import Scenario, check, seed
from tests.fakes.clock import FakeClock
from tests.helpers import Org


async def test_scenario(
    rt: Runtime, org: Org, clock: FakeClock, model_name: str, scenario: Scenario
) -> None:
    clock.set(scenario.now)
    seeded = await seed(rt, org.id, scenario)
    model = RecordingModel(
        AnthropicAgentModel(rt.settings, model=model_name, temperature=temperature_of(model_name))
    )
    rt.agent_model_override = model

    await runner.run(rt, seeded.run_id)

    outcome = await outcome_of(rt, seeded, model.turns)
    failures = check(scenario, outcome)
    input_tokens = sum(turn.input_tokens for turn in model.turns)
    output_tokens = sum(turn.output_tokens for turn in model.turns)
    price = price_of(model_name)
    RESULTS.append(
        Result(
            model=model_name,
            scenario=scenario.id,
            passed=not failures,
            failures=failures,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=(
                (input_tokens * price[0] + output_tokens * price[1]) / 1_000_000 if price else None
            ),
            seconds=round(model.seconds, 2),
            proposals=outcome.proposals,
        )
    )
    assert not failures, "\n".join([f"{model_name} on {scenario.id}:", *failures])
