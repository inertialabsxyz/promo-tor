"""Phase A.2's modules are still stubs (architecture §3.1).

Phase A.2 owns this file: delete it in the change that implements the scheduler, the publish
pipeline and the fake channel.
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

from promotor.channels import fake
from promotor.publisher import pipeline
from promotor.scheduler import offsets
from promotor.scheduler import service as scheduler

PHASE = "A.2"
HOOKS = ("assign_default_slots", "recompute_default_slots", "on_approved")


@pytest.mark.parametrize("module", [offsets, scheduler, pipeline, fake], ids=lambda m: m.__name__)
async def test_every_function_is_a_stub_or_a_hook(module: Any) -> None:
    await assert_module_is_stubbed(
        module, PHASE, hooks=HOOKS if module is scheduler else (), adapter_only=module is fake
    )


async def test_the_fake_channel_adapter_is_a_stub() -> None:
    await assert_adapter_is_stubbed(fake.FakeChannelAdapter, PHASE)


async def test_the_scheduler_hooks_do_nothing_instead_of_raising() -> None:
    rt, session, an_id = bare_runtime(), cast(Any, None), uuid.uuid4()
    assert await scheduler.assign_default_slots(rt, session, an_id) is None
    assert await scheduler.recompute_default_slots(rt, session, an_id) is None
    assert await scheduler.on_approved(rt, session, an_id) is None
    for name in HOOKS:
        assert_hook_is_marked(scheduler, name, PHASE)
