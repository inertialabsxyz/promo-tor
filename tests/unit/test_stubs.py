"""Later phases' stubs and hooks (architecture §3.1).

A stub raises `NotImplementedError("Phase A.N")`; a hook does nothing, so Phase A.1 code that
calls it works before its owner lands.
"""

import inspect
import re
import uuid
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from tests.fakes.clock import FakeClock

from promotor.agent import model as agent_model
from promotor.agent import prompt, runner, tools, triggers
from promotor.channels import email, fake, instagram, landing, x
from promotor.channels.base import MemoryCheckpoint
from promotor.config import Settings
from promotor.connections import crypto, oauth
from promotor.connections import service as connections
from promotor.hosting import expiry, poster, store
from promotor.hosting import landing as hosting_landing
from promotor.metrics import service as metrics
from promotor.proposals import service as proposals
from promotor.publisher import pipeline
from promotor.runtime import Runtime
from promotor.scheduler import offsets
from promotor.scheduler import service as scheduler
from promotor.schemas.enums import AgentTrigger

NOW = datetime(2026, 10, 2, 9, 0, tzinfo=UTC)

# Module -> owning phase, for every later-phase file in architecture §3.
STUB_MODULES: dict[Any, str] = {
    offsets: "A.2",
    scheduler: "A.2",
    pipeline: "A.2",
    fake: "A.2",
    landing: "A.3",
    store: "A.3",
    hosting_landing: "A.3",
    poster: "A.3",
    expiry: "A.3",
    email: "A.4",
    crypto: "A.4",
    connections: "A.4",
    x: "A.5",
    oauth: "A.5",
    instagram: "A.6",
    metrics: "A.7",
    agent_model: "A.7",
    tools: "A.7",
    prompt: "A.7",
    runner: "A.7",
    triggers: "A.7",
    proposals: "A.7",
}
HOOKS = {
    (scheduler, "assign_default_slots"),
    (scheduler, "recompute_default_slots"),
    (scheduler, "on_approved"),
    (expiry, "replace_with_cancelled"),
    (triggers, "enqueue"),
}


def _rt() -> Runtime:
    return Runtime(
        settings=Settings(_env_file=None),  # type: ignore[call-arg]
        clock=FakeClock(),
        sessionmaker=cast(Any, None),
        http=cast(Any, None),
    )


def _functions(module: Any) -> list[tuple[str, Any]]:
    found = []
    for name, member in inspect.getmembers(module):
        if getattr(member, "__module__", None) != module.__name__:
            continue
        if inspect.isfunction(member):
            found.append((name, member))
        elif inspect.isclass(member) and not getattr(member, "_is_protocol", False):
            found.extend(
                (f"{name}.{method_name}", method)
                for method_name, method in inspect.getmembers(member, inspect.isfunction)
                if method.__qualname__.startswith(name) and not method_name.startswith("__")
            )
    return found


def _dummy_args(function: Any) -> list[Any]:
    parameters = inspect.signature(function).parameters.values()
    return [None for p in parameters if p.default is p.empty and p.kind is not p.KEYWORD_ONLY]


def _dummy_kwargs(function: Any) -> dict[str, Any]:
    parameters = inspect.signature(function).parameters.values()
    return {p.name: None for p in parameters if p.default is p.empty and p.kind is p.KEYWORD_ONLY}


async def _call(function: Any) -> Any:
    result = function(*_dummy_args(function), **_dummy_kwargs(function))
    return await result if inspect.isawaitable(result) else result


@pytest.mark.parametrize("module", STUB_MODULES, ids=lambda module: module.__name__)
async def test_every_later_phase_function_is_a_stub_or_a_hook(module: Any) -> None:
    phase = STUB_MODULES[module]
    functions = [
        (name, function) for name, function in _functions(module) if (module, name) not in HOOKS
    ]
    for name, function in functions:
        with pytest.raises(NotImplementedError, match=re.escape(f"Phase {phase}")):
            await _call(function)
        source = inspect.getsource(module)
        assert f"# Phase {phase} stub — owner implements" in source, name
    assert functions or module in (fake, landing, email, x, instagram)


async def test_channel_adapter_stubs_raise_for_their_phase() -> None:
    rt = _rt()
    for adapter_class, phase in (
        (fake.FakeChannelAdapter, "A.2"),
        (landing.LandingAdapter, "A.3"),
        (email.ResendEmailAdapter, "A.4"),
        (x.XAdapter, "A.5"),
        (instagram.InstagramAdapter, "A.6"),
    ):
        adapter = adapter_class(rt)
        for call in (
            adapter.validate({}),
            adapter.publish(cast(Any, None), MemoryCheckpoint()),
            adapter.reconcile(cast(Any, None), MemoryCheckpoint()),
            adapter.fetch_metrics(cast(Any, None)),
        ):
            with pytest.raises(NotImplementedError, match=re.escape(f"Phase {phase}")):
                await call


async def test_the_five_hooks_do_nothing_instead_of_raising() -> None:
    rt, session, an_id = _rt(), cast(Any, None), uuid.uuid4()
    assert await scheduler.assign_default_slots(rt, session, an_id) is None
    assert await scheduler.recompute_default_slots(rt, session, an_id) is None
    assert await scheduler.on_approved(rt, session, an_id) is None
    assert await expiry.replace_with_cancelled(rt, session, an_id) is None
    assert await triggers.enqueue(rt, session, an_id, AgentTrigger.SOLD_OUT, NOW) is None
    for module, name in HOOKS:
        phase = STUB_MODULES[module]
        assert f"# Phase {phase} hook — owner implements\nasync def {name}(" in inspect.getsource(
            module
        )


def test_the_runtime_builds_later_phase_dependencies_lazily() -> None:
    rt = _rt()
    with pytest.raises(NotImplementedError, match=r"Phase A\.3"):
        _ = rt.asset_store
    with pytest.raises(NotImplementedError, match=r"Phase A\.7"):
        _ = rt.agent_model
    rt.asset_store_override = cast(Any, "store")
    rt.agent_model_override = cast(Any, "model")
    assert (rt.asset_store, rt.agent_model) == ("store", "model")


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
