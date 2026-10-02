"""Phase A.4's modules are still stubs (architecture §3.1).

Phase A.4 owns this file: delete it in the change that implements the connection store and the
email channel.
"""

from typing import Any

import pytest
from tests.stub_checks import assert_adapter_is_stubbed, assert_module_is_stubbed

from promotor.channels import email
from promotor.connections import crypto
from promotor.connections import service as connections

PHASE = "A.4"


@pytest.mark.parametrize("module", [email, crypto, connections], ids=lambda m: m.__name__)
async def test_every_function_is_a_stub(module: Any) -> None:
    await assert_module_is_stubbed(module, PHASE, adapter_only=module is email)


async def test_the_email_adapter_is_a_stub() -> None:
    await assert_adapter_is_stubbed(email.ResendEmailAdapter, PHASE)
