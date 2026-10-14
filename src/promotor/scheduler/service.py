"""Slots, overrides, pause and the kill switch (architecture §6, §10.1; FR-4, FR-12).

Owner: Phase A.2.

`scheduled` means a valid approval **and** a slot that has not passed. The three hooks below are
called by Phase A.1 code: campaign creation, an `eventDate` change and approval. Nothing here
publishes: the pipeline picks up `scheduled` items when they are due (architecture §10.2).
"""

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from promotor.api.errors import Conflict, ValidationFailed
from promotor.approvals import service as approvals
from promotor.audit import service as audit
from promotor.auth import Actor
from promotor.campaigns import lifecycle
from promotor.campaigns import service as campaigns
from promotor.channels import registry
from promotor.db.models import Campaign, CampaignItem, Event
from promotor.events import service as events
from promotor.observability import ITEMS_SCHEDULED
from promotor.runtime import Runtime
from promotor.scheduler import offsets
from promotor.schemas.enums import CampaignStatus, ItemStatus, SlotSource

log = structlog.get_logger(__name__)

VOID_ITEM_CANCELLED = "item_cancelled"
VOID_KILL_SWITCH = "kill_switch"


def _mark_scheduled(rt: Runtime, item: CampaignItem) -> None:
    lifecycle.mark_scheduled(item)
    channel = registry.channel_for(rt, item.kind, item.platform)
    if channel is not None:
        ITEMS_SCHEDULED.labels(channel=channel.value).inc()


def _settle(rt: Runtime, item: CampaignItem, now: datetime) -> None:
    """Bring an `approved` or `scheduled` item's status in line with its slot (architecture §6).

    An `on_approval` slot is now. Any other slot schedules the item only if it has not passed:
    one that has leaves the item `approved` until staff set a new one, so nothing is published
    late because it was approved, resumed or re-dated late.
    """
    if item.slot_source == SlotSource.ON_APPROVAL:
        item.scheduled_at = now
    usable = item.scheduled_at is not None and item.scheduled_at >= now
    status = lifecycle.status_of(item)
    if usable and status == ItemStatus.APPROVED:
        _mark_scheduled(rt, item)
    elif not usable and status == ItemStatus.SCHEDULED:
        lifecycle.mark_unscheduled(item)


async def assign_default_slots(rt: Runtime, session: AsyncSession, campaign_id: uuid.UUID) -> None:
    """Called by campaign creation: give each new item its default slot (§10.1). A default slot
    that has already passed is not kept: the item gets the source `passed` and no slot."""
    now = rt.clock.now()
    campaign = await session.get_one(Campaign, campaign_id)
    event = await session.get_one(Event, campaign.event_id)
    event_date = offsets.event_date(event.payload)
    items = await session.scalars(
        select(CampaignItem).where(CampaignItem.campaign_id == campaign.id)
    )
    for item in items:
        if not lifecycle.is_publishable(item):
            continue
        item.scheduled_at, source = offsets.default_slot(
            item.kind,
            item.variant,
            campaign_created_at=campaign.created_at,
            event_date=event_date,
            settings=rt.settings,
            now=now,
        )
        item.slot_source = source.value
    await session.flush()


async def recompute_default_slots(rt: Runtime, session: AsyncSession, event_id: uuid.UUID) -> None:
    """Called when `eventDate` changes: recompute `default` and `passed` slots; overrides
    survive (§10.1). A recomputed slot that has passed becomes `passed`, with no slot."""
    now = rt.clock.now()
    event = await session.get_one(Event, event_id)
    event_date = offsets.event_date(event.payload)
    rows = await session.execute(
        select(CampaignItem, Campaign)
        .join(Campaign, Campaign.id == CampaignItem.campaign_id)
        .where(
            Campaign.event_id == event_id,
            CampaignItem.slot_source.in_([SlotSource.DEFAULT.value, SlotSource.PASSED.value]),
        )
        .with_for_update(of=CampaignItem)
    )
    for item, campaign in rows.all():
        if not lifecycle.is_pending(item):
            continue
        item.scheduled_at, source = offsets.default_slot(
            item.kind,
            item.variant,
            campaign_created_at=campaign.created_at,
            event_date=event_date,
            settings=rt.settings,
            now=now,
        )
        item.slot_source = source.value
        if lifecycle.status_of(item) in lifecycle.PAUSABLE_STATUSES:
            _settle(rt, item, now)
    await session.flush()


async def on_approved(
    rt: Runtime, session: AsyncSession, item_id: uuid.UUID, *, publish_now: bool = False
) -> None:
    """Called by approval: set an `on_approval` slot to now, and move an item that has a slot to
    `scheduled` (architecture §6). With `publish_now`, the slot becomes now."""
    item = await session.get_one(CampaignItem, item_id)
    now = rt.clock.now()
    if publish_now:
        _publish_now(item, now)
    _settle(rt, item, now)
    await session.flush()


def check_slot_not_passed(item: CampaignItem, now: datetime) -> None:
    """A `409 slot_passed` if the item's slot can no longer be used (architecture §6).

    Approving or resuming such an item would leave it `approved` with nothing to publish it:
    staff give a new slot first, or ask for it to be published now.
    """
    if offsets.slot_has_passed(item.scheduled_at, item.slot_source, now):
        raise Conflict(
            "slot_passed",
            {
                "item_id": str(item.id),
                "scheduled_at": item.scheduled_at.isoformat() if item.scheduled_at else None,
                "slot_source": item.slot_source,
            },
        )


def _publish_now(item: CampaignItem, now: datetime) -> None:
    item.scheduled_at = now
    item.slot_source = SlotSource.OVERRIDE.value


async def set_slot(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    item_id: uuid.UUID,
    *,
    scheduled_at: datetime | None,
    publish_now: bool,
    actor: Actor,
) -> CampaignItem:
    """Set or override an item's slot, or publish it now (FR-4).

    A slot can be set on any unpublished item; it takes effect once the item holds a valid
    approval. "Publish now" needs that approval already: it is a `409` for an item that is not
    approved, so nothing is left waiting to go out the moment someone approves it.
    """
    item = await campaigns.get_item(session, organisation_id, item_id, for_update=True)
    if not lifecycle.is_pending(item):
        raise Conflict("not_schedulable", {"item_id": str(item.id), "status": item.status})
    now = rt.clock.now()
    status = lifecycle.status_of(item)
    # A failed item whose approval still stands (a missed slot, a channel error) can be given
    # a new slot without being approved again: its content has not changed.
    retryable = (
        status == ItemStatus.FAILED and await approvals.valid_approval(session, item) is not None
    )
    if publish_now:
        if status not in lifecycle.PAUSABLE_STATUSES and not retryable:
            raise Conflict("not_approved", {"item_id": str(item.id), "status": item.status})
        slot = now
    else:
        if scheduled_at is None:
            raise ValidationFailed(details="give either scheduled_at or publish_now")
        if scheduled_at < now:
            raise ValidationFailed("slot_in_past", {"now": now.isoformat()})
        slot = scheduled_at.astimezone(UTC)

    item.scheduled_at = slot
    item.slot_source = SlotSource.OVERRIDE.value
    if retryable:
        _mark_scheduled(rt, item)
    elif status in lifecycle.PAUSABLE_STATUSES:
        _settle(rt, item, now)
    await _audit_item(
        session,
        item,
        "item.slot_set",
        actor,
        now,
        {"scheduled_at": slot.isoformat(), "publish_now": publish_now, "status": item.status},
    )
    await session.flush()
    return item


async def pause_item(
    rt: Runtime, session: AsyncSession, organisation_id: uuid.UUID, item_id: uuid.UUID, actor: Actor
) -> CampaignItem:
    """Hold an approved or scheduled item."""
    item = await campaigns.get_item(session, organisation_id, item_id, for_update=True)
    lifecycle.pause(item)
    await _audit_item(
        session,
        item,
        "item.paused",
        actor,
        rt.clock.now(),
        {"reason": "staff", "paused_from": item.paused_from},
    )
    await session.flush()
    return item


async def resume_item(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    item_id: uuid.UUID,
    actor: Actor,
    *,
    publish_now: bool = False,
) -> CampaignItem:
    """Release a paused item to the status it was paused from.

    If its slot passed while it was held, the call is a `409 slot_passed` and the item stays
    paused: staff give a new slot first, or resume it with `publish_now`. A slot "on approval"
    becomes now.
    """
    item = await campaigns.get_item(session, organisation_id, item_id, for_update=True)
    now = rt.clock.now()
    if lifecycle.status_of(item) == ItemStatus.PAUSED and not publish_now:
        check_slot_not_passed(item, now)
    lifecycle.resume(item)
    if publish_now:
        _publish_now(item, now)
    _settle(rt, item, now)
    await _audit_item(
        session,
        item,
        "item.resumed",
        actor,
        now,
        {"status": item.status, **({"publish_now": True} if publish_now else {})},
    )
    await session.flush()
    return item


async def cancel_item(
    rt: Runtime, session: AsyncSession, organisation_id: uuid.UUID, item_id: uuid.UUID, actor: Actor
) -> CampaignItem:
    """Cancel one unpublished item."""
    item = await campaigns.get_item(session, organisation_id, item_id, for_update=True)
    now = rt.clock.now()
    lifecycle.cancel(item)
    await approvals.void_for_item(session, item.id, reason=VOID_ITEM_CANCELLED, now=now)
    await _audit_item(session, item, "item.cancelled", actor, now, {"reason": "staff"})
    await session.flush()
    return item


async def cancel_pending_for_event(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    host_event_ref: str,
    actor: Actor,
) -> list[CampaignItem]:
    """Kill switch: cancel every pending item of one event (FR-12). Returns the cancelled items."""
    event = await events.get_event(session, organisation_id, host_event_ref, for_update=True)
    return await _kill_switch(
        rt,
        session,
        organisation_id,
        Campaign.event_id == event.id,
        actor,
        {"scope": "event", "host_event_ref": host_event_ref},
    )


async def cancel_pending_for_organisation(
    rt: Runtime, session: AsyncSession, organisation_id: uuid.UUID, actor: Actor
) -> list[CampaignItem]:
    """Kill switch: cancel every pending item of the organisation (FR-12)."""
    # The lock order everywhere is event, campaign, item — as in event-change intake.
    await session.execute(
        select(Event.id)
        .where(Event.organisation_id == organisation_id)
        .order_by(Event.id)
        .with_for_update()
    )
    return await _kill_switch(
        rt,
        session,
        organisation_id,
        Campaign.organisation_id == organisation_id,
        actor,
        {"scope": "organisation"},
    )


async def _kill_switch(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    scope: Any,
    actor: Actor,
    detail: dict[str, Any],
) -> list[CampaignItem]:
    """Cancel every pending item of the active campaigns in `scope`, and stamp each campaign
    with `kill_switch_at`: the pipeline will not send an item approved before it, and open
    proposals older than it expire (architecture §14.4)."""
    now = rt.clock.now()
    active: Sequence[Campaign] = (
        await session.scalars(
            select(Campaign)
            .where(
                Campaign.organisation_id == organisation_id,
                Campaign.status == CampaignStatus.ACTIVE.value,
                scope,
            )
            .order_by(Campaign.created_at, Campaign.id)
            # FOR NO KEY UPDATE: enough to change `kill_switch_at`, and it does not block the
            # pipeline, which holds an item's row lock while it inserts an audit record that
            # references the campaign. FOR UPDATE would deadlock with it.
            .with_for_update(key_share=True)
        )
    ).all()
    cancelled: list[CampaignItem] = []
    if active:
        for campaign in active:
            campaign.kill_switch_at = now
        items = await session.scalars(
            select(CampaignItem)
            .where(CampaignItem.campaign_id.in_([campaign.id for campaign in active]))
            .order_by(CampaignItem.created_at, CampaignItem.id)
            .with_for_update()
        )
        for item in items:
            if not lifecycle.is_pending(item):
                continue
            await approvals.void_for_item(session, item.id, reason=VOID_KILL_SWITCH, now=now)
            lifecycle.cancel(item)
            cancelled.append(item)
            await audit.record(
                session,
                organisation_id=organisation_id,
                campaign_id=item.campaign_id,
                item_id=item.id,
                action="item.cancelled",
                actor=actor,
                at=now,
                detail={"reason": "kill_switch"},
            )
    await audit.record(
        session,
        organisation_id=organisation_id,
        action="kill_switch",
        actor=actor,
        at=now,
        detail={
            **detail,
            "campaign_ids": [str(campaign.id) for campaign in active],
            "cancelled_items": len(cancelled),
        },
    )
    await session.flush()
    log.info("kill_switch", cancelled_items=len(cancelled), campaigns=len(active), **detail)
    return cancelled


async def _audit_item(
    session: AsyncSession,
    item: CampaignItem,
    action: str,
    actor: Actor,
    now: datetime,
    detail: dict[str, Any],
) -> None:
    campaign = await session.get_one(Campaign, item.campaign_id)
    await audit.record(
        session,
        organisation_id=campaign.organisation_id,
        campaign_id=campaign.id,
        item_id=item.id,
        action=action,
        actor=actor,
        at=now,
        detail=detail,
    )
