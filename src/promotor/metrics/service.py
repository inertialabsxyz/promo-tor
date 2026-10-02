"""Sales intake and metric collection (architecture §14.1; FR-15). Owner: Phase A.7.

Stored metrics are aggregate integers. A payload with any other shape is rejected (EV-10).
"""

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from promotor.db.models import MetricSample, SalesSnapshot
from promotor.runtime import Runtime


# Phase A.7 stub — owner implements
async def record_sales(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    host_event_ref: str,
    *,
    tickets_sold: int,
    capacity: int,
    as_of: datetime,
) -> SalesSnapshot:
    """Store a sales snapshot and raise a `sales_milestone` trigger if a threshold is crossed."""
    raise NotImplementedError("Phase A.7")


# Phase A.7 stub — owner implements
async def collect_due(rt: Runtime, now: datetime) -> None:
    """Periodic task: call `fetch_metrics` for each published item inside the metrics window."""
    raise NotImplementedError("Phase A.7")


# Phase A.7 stub — owner implements
async def item_metrics(session: AsyncSession, campaign_id: uuid.UUID) -> Sequence[MetricSample]:
    """Read: the metric samples of a campaign's items, oldest first."""
    raise NotImplementedError("Phase A.7")


# Phase A.7 stub — owner implements
async def sales_pace(session: AsyncSession, event_id: uuid.UUID) -> Sequence[SalesSnapshot]:
    """Read: an event's sales snapshots, oldest first."""
    raise NotImplementedError("Phase A.7")
