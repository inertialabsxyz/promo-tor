"""Landing page expiry and cancellation (architecture §12; FR-8, FR-6). Owner: Phase A.3."""

import uuid
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from promotor.runtime import Runtime


# Phase A.3 stub — owner implements
async def expire_due(rt: Runtime, now: datetime) -> None:
    """Periodic task: replace or remove landing pages whose expiry has passed."""
    raise NotImplementedError("Phase A.3")


# Phase A.3 hook — owner implements
async def replace_with_cancelled(
    rt: Runtime, session: AsyncSession, campaign_id: uuid.UUID
) -> None:
    """Called on event cancellation: replace a published landing page with a "cancelled" page."""
    return None
