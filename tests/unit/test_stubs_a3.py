"""Phase A.3's landing page expiry is still a stub (architecture §3.1).

Phase A.3 owns this file: delete it in the change that implements expiry.
"""

import uuid
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from tests.stub_checks import assert_hook_is_marked, bare_runtime

from promotor.hosting import expiry

PHASE = "A.3"


async def test_expire_due_is_a_stub() -> None:
    with pytest.raises(NotImplementedError, match=r"Phase A\.3"):
        await expiry.expire_due(bare_runtime(), datetime(2026, 10, 2, tzinfo=UTC))


async def test_the_cancellation_hook_does_nothing_instead_of_raising() -> None:
    rt, session = bare_runtime(), cast(Any, None)
    assert await expiry.replace_with_cancelled(rt, session, uuid.uuid4()) is None
    assert_hook_is_marked(expiry, "replace_with_cancelled", PHASE)
