"""Phase A.5's modules are still stubs (architecture §3.1).

Phase A.5 owns this file: delete it in the change that implements the OAuth helpers and the X
channel.
"""

from typing import Any

import pytest
from tests.stub_checks import assert_adapter_is_stubbed, assert_module_is_stubbed

from promotor.channels import x
from promotor.connections import oauth

PHASE = "A.5"


@pytest.mark.parametrize("module", [x, oauth], ids=lambda m: m.__name__)
async def test_every_function_is_a_stub(module: Any) -> None:
    await assert_module_is_stubbed(module, PHASE, adapter_only=module is x)


async def test_the_x_adapter_is_a_stub() -> None:
    await assert_adapter_is_stubbed(x.XAdapter, PHASE)
