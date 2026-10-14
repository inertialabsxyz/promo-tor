"""Sales intake and metric collection (architecture §14.1; FR-15). Owner: Phase A.7.

Stored metrics are aggregate integers. A payload with any other shape is rejected (EV-10).

A collection that fails puts the item on hold (`metric_holds`) and is logged once. A failure that
can pass is tried again at the next collection time; one that cannot (`PermanentError`: the
connection is expired or missing, the platform refuses the call) waits until the connection to
the item's channel changes (inertialabsxyz/promo-tor#63).
"""

import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from promotor.agent import triggers
from promotor.api.errors import ValidationFailed
from promotor.channels import registry
from promotor.channels.base import PermanentError, PublishedRef
from promotor.db.models import (
    Campaign,
    CampaignItem,
    Connection,
    MetricHold,
    MetricSample,
    SalesSnapshot,
)
from promotor.db.session import session_scope
from promotor.events import service as events
from promotor.runtime import Runtime
from promotor.schemas.enums import (
    AgentTrigger,
    CampaignStatus,
    ConnectionChannel,
    EventStatus,
    ItemStatus,
)

log = structlog.get_logger(__name__)

BATCH_SIZE = 200
MAX_METRIC_NAME_LENGTH = 100
# A count beyond this is not a count of anything a campaign of this size can have.
MAX_COUNT = 10**12


class InvalidMetrics(ValueError):
    """A metric sample that is not a flat mapping of names to aggregate integers (EV-10)."""


def aggregate_integers(metrics: Any) -> dict[str, int]:
    """`metrics` as a flat mapping of names to non-negative integers, or `InvalidMetrics`.

    Anything else — a nested value, a list, a string, a number that is not an integer — could
    carry data about one recipient, so the whole sample is refused, never trimmed (EV-10).
    """
    if not isinstance(metrics, Mapping):
        raise InvalidMetrics("metrics must be a mapping of names to integers")
    checked: dict[str, int] = {}
    for name, value in metrics.items():
        if not isinstance(name, str) or not 0 < len(name) <= MAX_METRIC_NAME_LENGTH:
            raise InvalidMetrics("a metric name must be a short string")
        # `bool` is a subclass of `int`; a flag is not a count.
        if isinstance(value, bool) or not isinstance(value, int):
            raise InvalidMetrics("a metric value must be an integer")
        if not 0 <= value <= MAX_COUNT:
            raise InvalidMetrics("a metric value must be a non-negative count")
        checked[name] = value
    return checked


def milestones_crossed(milestones: Sequence[float], previous: float, current: float) -> list[float]:
    """The thresholds in `milestones` that lie above `previous` and at or below `current`."""
    return [milestone for milestone in milestones if previous < milestone <= current]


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
    counts = (tickets_sold, capacity)
    if any(isinstance(count, bool) or not isinstance(count, int) for count in counts):
        raise ValidationFailed(details="tickets_sold and capacity must be integers")
    if tickets_sold < 0 or capacity <= 0 or tickets_sold > capacity:
        raise ValidationFailed(details="tickets_sold must be between 0 and capacity")
    now = rt.clock.now()
    # The event lock puts two reports for one event in order, so a milestone is raised once.
    event = await events.get_event(session, organisation_id, host_event_ref, for_update=True)
    latest = await session.scalar(
        select(SalesSnapshot)
        .where(SalesSnapshot.event_id == event.id)
        .order_by(SalesSnapshot.as_of.desc(), SalesSnapshot.created_at.desc())
        .limit(1)
    )
    snapshot = SalesSnapshot(
        event_id=event.id,
        tickets_sold=tickets_sold,
        capacity=capacity,
        as_of=as_of,
        created_at=now,
    )
    session.add(snapshot)
    await session.flush()

    # A report older than the latest one says nothing new about the pace.
    in_order = latest is None or as_of > latest.as_of
    if in_order and event.status == EventStatus.ACTIVE:
        previous = latest.tickets_sold / latest.capacity if latest is not None else 0.0
        crossed = milestones_crossed(
            rt.settings.agent_sales_milestones, previous, tickets_sold / capacity
        )
        if crossed:
            campaign_ids = await session.scalars(
                select(Campaign.id).where(
                    Campaign.event_id == event.id, Campaign.status == CampaignStatus.ACTIVE.value
                )
            )
            for campaign_id in campaign_ids.all():
                try:
                    # In a savepoint: an agent failure must not lose the sales report (NFR-8).
                    async with session.begin_nested():
                        await triggers.enqueue(
                            rt, session, campaign_id, AgentTrigger.SALES_MILESTONE, now
                        )
                except Exception:
                    log.exception("agent_trigger_error", campaign_id=str(campaign_id))
            log.info("sales_milestone", host_event_ref=host_event_ref, milestones=crossed)
    return snapshot


async def collect_due(rt: Runtime, now: datetime) -> None:
    """Periodic task: call `fetch_metrics` for each published item inside the metrics window."""
    window_start = now - timedelta(days=rt.settings.metrics_window_days)
    refreshed_after = now - timedelta(seconds=rt.settings.metrics_refresh_seconds)
    last_sample = (
        select(MetricSample.item_id, func.max(MetricSample.collected_at).label("collected_at"))
        .group_by(MetricSample.item_id)
        .subquery()
    )
    async with rt.sessionmaker() as session:
        due = (
            await session.execute(
                select(CampaignItem, Campaign.organisation_id)
                .join(Campaign, Campaign.id == CampaignItem.campaign_id)
                .outerjoin(last_sample, last_sample.c.item_id == CampaignItem.id)
                .outerjoin(MetricHold, MetricHold.item_id == CampaignItem.id)
                .outerjoin(
                    Connection,
                    and_(
                        Connection.organisation_id == Campaign.organisation_id,
                        Connection.channel == MetricHold.channel,
                    ),
                )
                .where(
                    CampaignItem.status == ItemStatus.PUBLISHED.value,
                    CampaignItem.published_ref.is_not(None),
                    CampaignItem.published_at >= window_start,
                    last_sample.c.collected_at.is_(None)
                    | (last_sample.c.collected_at <= refreshed_after),
                    or_(
                        MetricHold.item_id.is_(None),
                        MetricHold.retry_at <= now,
                        # Held until the connection changes: a new connect, or new tokens.
                        and_(
                            MetricHold.retry_at.is_(None),
                            Connection.updated_at > MetricHold.held_at,
                        ),
                    ),
                )
                .order_by(CampaignItem.published_at, CampaignItem.id)
                .limit(BATCH_SIZE)
            )
        ).all()
    for item, organisation_id in due:
        try:
            await _collect_one(rt, item, organisation_id, now)
        except PermanentError as exc:
            # Cannot pass by itself: one line, then nothing until the connection changes.
            log.warning(
                "metrics_collect_stopped",
                item_id=str(item.id),
                failure_code=exc.failure_code,
                error=str(exc),
            )
            await _hold(rt, item, failure_code=exc.failure_code, retry_at=None)
        except Exception:
            # One item's failure does not stop the others. Tried again at the next collection
            # time, not at each tick.
            log.exception("metrics_collect_error", item_id=str(item.id))
            retry_at = now + timedelta(seconds=rt.settings.metrics_refresh_seconds)
            await _hold(rt, item, failure_code=None, retry_at=retry_at)


async def _hold(
    rt: Runtime,
    item: CampaignItem,
    *,
    failure_code: str | None,
    retry_at: datetime | None,
) -> None:
    """Put an item's metrics on hold: until `retry_at`, or, without it, until the connection to
    the item's channel changes."""
    channel = registry.channel_for(rt, item.kind, item.platform)
    connection_channel = (
        ConnectionChannel(channel.value)
        if channel is not None and channel.value in set(ConnectionChannel)
        else None
    )
    values = {
        "channel": connection_channel.value if connection_channel is not None else None,
        "failure_code": failure_code,
        # The time now, not the tick's: a connection changed earlier in this tick is not new.
        "held_at": rt.clock.now(),
        "retry_at": retry_at,
    }
    try:
        async with session_scope(rt.sessionmaker) as session:
            await session.execute(
                insert(MetricHold)
                .values(id=uuid.uuid4(), item_id=item.id, **values)
                .on_conflict_do_update(index_elements=["item_id"], set_=values)
            )
    except Exception:
        log.exception("metrics_hold_error", item_id=str(item.id))


async def _collect_one(
    rt: Runtime, item: CampaignItem, organisation_id: uuid.UUID, now: datetime
) -> None:
    assert item.published_ref is not None and item.published_at is not None  # the query's filter
    published = PublishedRef(
        item_id=item.id,
        organisation_id=organisation_id,
        ref=item.published_ref,
        url=item.published_url,
        published_at=item.published_at,
    )
    try:
        sample = await registry.adapter_for(rt, item).fetch_metrics(published)
    except NotImplementedError:
        return
    if sample is None:
        return
    try:
        metrics = aggregate_integers(sample.metrics)
    except InvalidMetrics as exc:
        # Nothing of the sample is kept, and its values are not logged.
        log.warning("metrics_rejected", item_id=str(item.id), reason=str(exc))
        return
    async with session_scope(rt.sessionmaker) as session:
        session.add(
            MetricSample(
                item_id=item.id,
                source=str(sample.source)[:MAX_METRIC_NAME_LENGTH],
                metrics=metrics,
                collected_at=now,
            )
        )
        # Collected: any hold is over.
        await session.execute(delete(MetricHold).where(MetricHold.item_id == item.id))


async def item_metrics(session: AsyncSession, campaign_id: uuid.UUID) -> Sequence[MetricSample]:
    """Read: the metric samples of a campaign's items, oldest first."""
    return (
        await session.scalars(
            select(MetricSample)
            .join(CampaignItem, CampaignItem.id == MetricSample.item_id)
            .where(CampaignItem.campaign_id == campaign_id)
            .order_by(MetricSample.collected_at, MetricSample.id)
        )
    ).all()


async def sales_pace(session: AsyncSession, event_id: uuid.UUID) -> Sequence[SalesSnapshot]:
    """Read: an event's sales snapshots, oldest first."""
    return (
        await session.scalars(
            select(SalesSnapshot)
            .where(SalesSnapshot.event_id == event_id)
            .order_by(SalesSnapshot.as_of, SalesSnapshot.created_at, SalesSnapshot.id)
        )
    ).all()
