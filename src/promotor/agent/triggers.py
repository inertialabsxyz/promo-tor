"""Agent triggers (architecture §14.2; FR-16). Owner: Phase A.7.

A trigger is an `agent_runs` row with status `pending` and a `not_before` time. `enqueue` is called
by earlier phases' code from day one, so its stub does nothing instead of raising (§3.1).
"""

import uuid
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from promotor.runtime import Runtime
from promotor.schemas.enums import AgentTrigger


# Phase A.7 hook — owner implements
async def enqueue(
    rt: Runtime,
    session: AsyncSession,
    campaign_id: uuid.UUID,
    trigger: AgentTrigger,
    not_before: datetime,
) -> None:
    """Called on sold-out (A.1) and on published and failed (A.2): queue a run, unless one of
    this trigger type is already pending for the campaign."""
    return None


# Phase A.7 stub — owner implements
async def run_due(rt: Runtime, now: datetime) -> None:
    """Periodic task: add `scheduled` triggers for active campaigns and start at most one pending
    run whose `not_before` has passed; the rest stay `pending` for the next tick (§10.4)."""
    raise NotImplementedError("Phase A.7")
