"""Phase A.3's modules are still stubs (architecture §3.1).

Phase A.3 owns this file: delete it in the change that implements hosting and the landing
channel.
"""

import uuid
from typing import Any, cast

import pytest
from tests.stub_checks import (
    assert_adapter_is_stubbed,
    assert_hook_is_marked,
    assert_module_is_stubbed,
    bare_runtime,
)

from promotor.channels import landing
from promotor.hosting import expiry, poster, store
from promotor.hosting import landing as hosting_landing

PHASE = "A.3"
HOOKS = ("replace_with_cancelled",)


@pytest.mark.parametrize(
    "module", [landing, store, hosting_landing, poster, expiry], ids=lambda m: m.__name__
)
async def test_every_function_is_a_stub_or_a_hook(module: Any) -> None:
    await assert_module_is_stubbed(
        module, PHASE, hooks=HOOKS if module is expiry else (), adapter_only=module is landing
    )


async def test_the_landing_adapter_is_a_stub() -> None:
    await assert_adapter_is_stubbed(landing.LandingAdapter, PHASE)


async def test_the_cancellation_hook_does_nothing_instead_of_raising() -> None:
    rt, session = bare_runtime(), cast(Any, None)
    assert await expiry.replace_with_cancelled(rt, session, uuid.uuid4()) is None
    assert_hook_is_marked(expiry, "replace_with_cancelled", PHASE)


def test_the_runtime_builds_the_asset_store_lazily() -> None:
    rt = bare_runtime()
    with pytest.raises(NotImplementedError, match=r"Phase A\.3"):
        _ = rt.asset_store
    rt.asset_store_override = cast(Any, "store")
    assert rt.asset_store == "store"
