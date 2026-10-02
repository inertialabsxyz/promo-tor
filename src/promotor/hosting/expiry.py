"""Landing page expiry and cancellation (architecture §12; FR-8, FR-6). Owner: Phase A.3."""

import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from promotor.config import Settings
from promotor.runtime import Runtime


def expiry_time(settings: Settings, event: Mapping[str, Any]) -> datetime | None:
    """When the event's landing page expires: `landing_expiry_days` after its `eventDate`.
    None for an event with no date — its page stays until the event is cancelled."""
    raw = event.get("eventDate")
    if not raw:
        return None
    return datetime.fromisoformat(raw) + timedelta(days=settings.landing_expiry_days)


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
