"""The publish pipeline: claim, gate, mark, send, record, recover (architecture §10.2, §10.3).

Owner: Phase A.2. This is the only module that calls `ChannelAdapter.publish` (architecture §3.2).
"""

import uuid
from datetime import datetime

from promotor.runtime import Runtime


# Phase A.2 stub — owner implements
async def run_due(rt: Runtime, now: datetime) -> None:
    """Periodic task: publish every item whose slot is due, and recover items left in
    `publishing` (FR-5, EV-6)."""
    raise NotImplementedError("Phase A.2")


# Phase A.2 stub — owner implements
async def publish_item(rt: Runtime, item_id: uuid.UUID, now: datetime) -> None:
    """Gate, mark, send and record one claimed item (§10.2 steps 2 to 5)."""
    raise NotImplementedError("Phase A.2")


# Phase A.2 stub — owner implements
async def recover_stuck(rt: Runtime, now: datetime) -> None:
    """Reconcile items left in `publishing` longer than the publishing timeout (§10.3)."""
    raise NotImplementedError("Phase A.2")
