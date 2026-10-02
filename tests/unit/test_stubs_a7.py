"""Phase A.7's modules are still stubs (architecture §3.1).

Phase A.7 owns this file: delete it in the change that implements metrics, the campaign agent
and proposals. The tool allow-list at the end is not a stub check — keep it, in a module of
A.7's own.
"""

import uuid
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from tests.stub_checks import assert_hook_is_marked, assert_module_is_stubbed, bare_runtime

from promotor.agent import model as agent_model
from promotor.agent import prompt, runner, tools, triggers
from promotor.metrics import service as metrics
from promotor.proposals import service as proposals
from promotor.schemas.enums import AgentTrigger

PHASE = "A.7"
NOW = datetime(2026, 10, 2, 9, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "module",
    [metrics, agent_model, tools, prompt, runner, triggers, proposals],
    ids=lambda m: m.__name__,
)
async def test_every_function_is_a_stub_or_a_hook(module: Any) -> None:
    await assert_module_is_stubbed(module, PHASE, hooks=("enqueue",) if module is triggers else ())


async def test_the_trigger_hook_does_nothing_instead_of_raising() -> None:
    rt, session = bare_runtime(), cast(Any, None)
    assert await triggers.enqueue(rt, session, uuid.uuid4(), AgentTrigger.SOLD_OUT, NOW) is None
    assert_hook_is_marked(triggers, "enqueue", PHASE)


def test_the_runtime_builds_the_agent_model_lazily() -> None:
    rt = bare_runtime()
    with pytest.raises(NotImplementedError, match=r"Phase A\.7"):
        _ = rt.agent_model
    rt.agent_model_override = cast(Any, "model")
    assert rt.agent_model == "model"


def test_the_agent_tool_surface_is_the_allow_list() -> None:
    assert tools.TOOL_NAMES == (
        "get_campaign",
        "get_schedule",
        "get_metrics",
        "get_sales_pace",
        "get_proposal_history",
        "regenerate_content",
        "create_proposal",
    )
