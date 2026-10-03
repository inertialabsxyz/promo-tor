"""Fixtures and the per-model summary for the agent evals (architecture §14.5).

The evals call the real model, so they are never part of `make check`. Without
`PROMOTOR_ANTHROPIC_API_KEY` every eval test is skipped. promo-kit is faked; the database is the
Compose Postgres, as for the integration tests.
"""

import json
from typing import Any

import pytest

from promotor.config import Settings
from tests.agenting import agent_on
from tests.eval.harness import (
    RESULTS,
    RESULTS_DIR,
    SKIP_REASON,
    EvalPromoKit,
    api_key,
    eval_models,
    price_of,
    summary_markdown,
    summary_rows,
)
from tests.eval.scenarios import Scenario, load_scenarios
from tests.fakes.promokit import FakePromoKit


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "model_name" in metafunc.fixturenames:
        metafunc.parametrize("model_name", eval_models())
    if "scenario" in metafunc.fixturenames:
        scenarios = load_scenarios()
        metafunc.parametrize("scenario", scenarios, ids=[scenario.id for scenario in scenarios])


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if api_key() is not None:
        return
    for item in items:
        if "model_name" in getattr(item, "fixturenames", ()):
            item.add_marker(pytest.mark.skip(reason=SKIP_REASON))


@pytest.fixture
def promokit() -> FakePromoKit:
    return EvalPromoKit()


@pytest.fixture
def settings(settings: Settings, model_name: str, scenario: Scenario) -> Settings:
    price = price_of(model_name)
    return agent_on(
        settings,
        anthropic_api_key=Settings().anthropic_api_key,
        agent_model=model_name,
        agent_max_open_proposals=scenario.max_open_proposals,
        agent_input_price_per_mtok=price[0] if price else None,
        agent_output_price_per_mtok=price[1] if price else None,
    )


def pytest_terminal_summary(terminalreporter: Any) -> None:
    if not RESULTS:
        return
    markdown = summary_markdown(RESULTS)
    RESULTS_DIR.mkdir(exist_ok=True)
    (RESULTS_DIR / "summary.md").write_text(markdown + "\n")
    (RESULTS_DIR / "summary.json").write_text(
        json.dumps(
            {
                "models": summary_rows(RESULTS),
                "runs": [result.__dict__ for result in RESULTS],
            },
            indent=2,
        )
        + "\n"
    )
    terminalreporter.section("agent eval summary")
    terminalreporter.write_line(markdown)
    terminalreporter.write_line(f"\nWritten to {RESULTS_DIR / 'summary.md'}")
