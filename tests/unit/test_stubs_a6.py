"""Phase A.6's module is still a stub (architecture §3.1).

Phase A.6 owns this file: delete it in the change that implements the Instagram channel.
"""

from tests.stub_checks import assert_adapter_is_stubbed, assert_module_is_stubbed

from promotor.channels import instagram

PHASE = "A.6"


async def test_every_function_is_a_stub() -> None:
    await assert_module_is_stubbed(instagram, PHASE, adapter_only=True)


async def test_the_instagram_adapter_is_a_stub() -> None:
    await assert_adapter_is_stubbed(instagram.InstagramAdapter, PHASE)
