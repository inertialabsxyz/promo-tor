"""Checks that a later phase's module is still a stub (architecture §3.1).

A stub raises `NotImplementedError("Phase A.N")`; a hook does nothing, so Phase A.1 code that
calls it works before its owner lands. The assertions live in one test module per owning phase
(`tests/unit/test_stubs_a<N>.py`, `tests/integration/test_stub_routes_a<N>.py`), so the phase that
implements a module deletes its own file and no two phases edit the same one.
"""

import inspect
import re
from typing import Any, cast

import pytest

from promotor.channels.base import MemoryCheckpoint
from promotor.config import Settings
from promotor.runtime import Runtime
from tests.fakes.clock import FakeClock


def bare_runtime() -> Runtime:
    """A runtime with no database and no HTTP client: enough to call a stub."""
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


async def assert_module_is_stubbed(
    module: Any, phase: str, *, hooks: tuple[str, ...] = (), adapter_only: bool = False
) -> None:
    """Every function of `module` but its hooks raises `NotImplementedError("Phase <phase>")`
    and carries the stub comment. `adapter_only` allows a module that holds nothing but an
    adapter class."""
    functions = [(name, function) for name, function in _functions(module) if name not in hooks]
    for name, function in functions:
        with pytest.raises(NotImplementedError, match=re.escape(f"Phase {phase}")):
            await _call(function)
        assert f"# Phase {phase} stub — owner implements" in inspect.getsource(module), name
    assert functions or adapter_only


async def assert_adapter_is_stubbed(adapter_class: Any, phase: str) -> None:
    adapter = adapter_class(bare_runtime())
    for call in (
        adapter.validate({}),
        adapter.publish(cast(Any, None), MemoryCheckpoint()),
        adapter.reconcile(cast(Any, None), MemoryCheckpoint()),
        adapter.fetch_metrics(cast(Any, None)),
    ):
        with pytest.raises(NotImplementedError, match=re.escape(f"Phase {phase}")):
            await call


def assert_hook_is_marked(module: Any, name: str, phase: str) -> None:
    marker = f"# Phase {phase} hook — owner implements\nasync def {name}("
    assert marker in inspect.getsource(module)


def assert_route_is_stubbed(response: Any, phase: str) -> None:
    assert response.status_code == 501, response.text
    assert response.json() == {"error": "not_implemented", "details": f"Phase {phase}"}
