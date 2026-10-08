"""Event-change intake (FR-6, D4; architecture §8.1).

The host is the source of truth for event facts. A changed fact voids the approval of every
unpublished item that depends on it; a cancellation stops everything pending; a sell-out pauses
what is approved or scheduled. Published items are never changed — the host is told which are
affected so staff can decide.
"""

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from promotor.agent import triggers
from promotor.api.errors import Conflict, NotFound, ValidationFailed
from promotor.approvals import service as approvals
from promotor.audit import service as audit
from promotor.auth import Actor
from promotor.campaigns import lifecycle
from promotor.db.models import Campaign, CampaignItem, Event, WebhookReceipt
from promotor.hosting import expiry
from promotor.runtime import Runtime
from promotor.scheduler import service as scheduler
from promotor.schemas.enums import (
    TRACKED_FACTS,
    AgentTrigger,
    CampaignStatus,
    EventChangeType,
    EventStatus,
    ItemStatus,
    WebhookEventType,
)
from promotor.schemas.events import EventChangeRequest, EventIn
from promotor.webhooks import outbound

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class ChangeResult:
    duplicate: bool
    event: Event


def changed_facts(old: Mapping[str, Any], new: Mapping[str, Any]) -> list[str]:
    """The tracked facts (architecture §5) that differ between two payloads."""
    return [fact for fact in TRACKED_FACTS if old.get(fact) != new.get(fact)]


async def get_event(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    host_event_ref: str,
    *,
    for_update: bool = False,
) -> Event:
    statement = select(Event).where(
        Event.organisation_id == organisation_id, Event.host_event_ref == host_event_ref
    )
    if for_update:
        statement = statement.with_for_update()
    event = await session.scalar(statement)
    if event is None:
        raise NotFound("event_not_found", {"host_event_ref": host_event_ref})
    return event


async def ensure_event(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    event_in: EventIn,
    actor: Actor,
) -> Event:
    """The event a new campaign belongs to: created if new, otherwise brought up to date.

    If the host's event differs from the stored one in a tracked fact, that is a fact change like
    any other, so existing campaigns for the event are treated exactly as in `apply_update`.
    """
    now = rt.clock.now()
    payload = event_in.payload()
    await session.execute(
        insert(Event)
        .values(
            id=uuid.uuid4(),
            organisation_id=organisation_id,
            host_event_ref=event_in.host_event_ref,
            payload=payload,
            status=EventStatus.ACTIVE.value,
            facts_version=1,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=["organisation_id", "host_event_ref"])
    )
    event = await get_event(session, organisation_id, event_in.host_event_ref, for_update=True)
    if event.status == EventStatus.CANCELLED:
        raise Conflict("event_cancelled", {"host_event_ref": event.host_event_ref})
    if event.payload != payload:
        await apply_update(rt, session, event, payload, actor)
    return event


async def apply_change(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    host_event_ref: str,
    change: EventChangeRequest,
    actor: Actor,
) -> ChangeResult:
    """Apply one signed host notification. A repeated `delivery_id` is acknowledged and ignored."""
    now = rt.clock.now()
    if change.event is not None and change.event.host_event_ref != host_event_ref:
        raise ValidationFailed(details="event.host_event_ref does not match the URL")
    event = await get_event(session, organisation_id, host_event_ref, for_update=True)

    inserted = await session.scalar(
        insert(WebhookReceipt)
        .values(
            id=uuid.uuid4(),
            organisation_id=organisation_id,
            delivery_id=change.delivery_id,
            received_at=now,
        )
        .on_conflict_do_nothing(index_elements=["organisation_id", "delivery_id"])
        .returning(WebhookReceipt.id)
    )
    if inserted is None:
        log.info("event_change_duplicate", host_event_ref=host_event_ref)
        return ChangeResult(duplicate=True, event=event)

    if change.type == EventChangeType.UPDATED:
        assert change.event is not None  # enforced by EventChangeRequest
        await apply_update(rt, session, event, change.event.payload(), actor)
    elif change.type == EventChangeType.CANCELLED:
        await cancel_event(rt, session, event, actor)
    else:
        await mark_sold_out(rt, session, event, actor)
    await session.flush()
    log.info(
        "event_change_applied",
        host_event_ref=host_event_ref,
        type=change.type.value,
        event_status=event.status,
        facts_version=event.facts_version,
    )
    return ChangeResult(duplicate=False, event=event)


async def apply_update(
    rt: Runtime, session: AsyncSession, event: Event, payload: Mapping[str, Any], actor: Actor
) -> list[str]:
    """Store the new payload; if a tracked fact changed, void dependent approvals (EV-4).

    Returns the tracked facts that changed.
    """
    now = rt.clock.now()
    changed = changed_facts(event.payload, payload)
    event.payload = dict(payload)
    event.updated_at = now
    if not changed:
        return []

    event.facts_version += 1
    await audit.record(
        session,
        organisation_id=event.organisation_id,
        action="event.updated",
        actor=actor,
        at=now,
        detail={
            "host_event_ref": event.host_event_ref,
            "changed_facts": changed,
            "facts_version": event.facts_version,
        },
    )
    campaigns, items = await _campaigns_and_items(session, event.id)
    for item in items:
        if (
            not lifecycle.is_pending(item)
            or item.current_version_id is None
            or not set(item.depends_on) & set(changed)
        ):
            continue
        await approvals.void_for_item(session, item.id, reason=approvals.VOID_FACT_CHANGE, now=now)
        lifecycle.mark_needs_reapproval(item)
        await audit.record(
            session,
            organisation_id=event.organisation_id,
            campaign_id=item.campaign_id,
            item_id=item.id,
            action="item.needs_reapproval",
            actor=actor,
            at=now,
            detail={"changed_facts": changed, "facts_version": event.facts_version},
        )
        await outbound.enqueue(
            session,
            organisation_id=event.organisation_id,
            event_type=WebhookEventType.ITEM_NEEDS_REAPPROVAL,
            payload={
                **outbound.item_payload(item, event.host_event_ref),
                "changed_facts": changed,
            },
            now=now,
        )
    await session.flush()
    # Imported here, not at the top of the module: `campaigns.service` imports this module.
    from promotor.campaigns import service as campaign_service

    # After the approvals are voided as a fact change, and not before: the new version would
    # void them as an edit.
    for item in await campaign_service.derive_for_changed_facts(rt, session, event, actor):
        lifecycle.mark_needs_reapproval(item)
    await session.flush()
    if "eventDate" in changed:
        await scheduler.recompute_default_slots(rt, session, event.id)
    await _notify_published_affected(
        session, event, items, change=EventChangeType.UPDATED, changed=changed, now=now
    )
    return changed


async def cancel_event(rt: Runtime, session: AsyncSession, event: Event, actor: Actor) -> None:
    """The event and its campaigns become `cancelled`, and so does every unpublished item."""
    if event.status == EventStatus.CANCELLED:
        return
    now = rt.clock.now()
    event.status = EventStatus.CANCELLED.value
    event.updated_at = now
    await audit.record(
        session,
        organisation_id=event.organisation_id,
        action="event.cancelled",
        actor=actor,
        at=now,
        detail={"host_event_ref": event.host_event_ref},
    )
    campaigns, items = await _campaigns_and_items(session, event.id)
    for campaign in campaigns:
        campaign.status = CampaignStatus.CANCELLED.value
    for item in items:
        if not lifecycle.is_pending(item):
            continue
        await approvals.void_for_item(
            session, item.id, reason=approvals.VOID_EVENT_CANCELLED, now=now
        )
        lifecycle.cancel(item)
        await audit.record(
            session,
            organisation_id=event.organisation_id,
            campaign_id=item.campaign_id,
            item_id=item.id,
            action="item.cancelled",
            actor=actor,
            at=now,
            detail={"reason": "event_cancelled"},
        )
    await session.flush()
    for campaign in campaigns:
        # A published landing page is replaced with a "cancelled" page (A.3).
        await expiry.replace_with_cancelled(rt, session, campaign.id)
    await _notify_published_affected(
        session, event, items, change=EventChangeType.CANCELLED, changed=[], now=now
    )


async def mark_sold_out(rt: Runtime, session: AsyncSession, event: Event, actor: Actor) -> None:
    """The event becomes `sold_out`; every `approved` or `scheduled` item becomes `paused`.

    A repeated notification does nothing, so it cannot pause the sold-out replacement staff have
    since accepted (FR-19).
    """
    if event.status != EventStatus.ACTIVE:
        return
    now = rt.clock.now()
    event.status = EventStatus.SOLD_OUT.value
    event.updated_at = now
    await audit.record(
        session,
        organisation_id=event.organisation_id,
        action="event.sold_out",
        actor=actor,
        at=now,
        detail={"host_event_ref": event.host_event_ref},
    )
    campaigns, items = await _campaigns_and_items(session, event.id)
    for campaign in campaigns:
        paused: list[CampaignItem] = []
        for item in items:
            if (
                item.campaign_id != campaign.id
                or not lifecycle.is_publishable(item)
                or lifecycle.status_of(item) not in lifecycle.PAUSABLE_STATUSES
            ):
                continue
            lifecycle.pause(item)
            paused.append(item)
            await audit.record(
                session,
                organisation_id=event.organisation_id,
                campaign_id=campaign.id,
                item_id=item.id,
                action="item.paused",
                actor=actor,
                at=now,
                detail={"reason": "sold_out", "paused_from": item.paused_from},
            )
        if paused:
            await outbound.enqueue(
                session,
                organisation_id=event.organisation_id,
                event_type=WebhookEventType.ITEMS_PAUSED,
                payload={
                    "host_event_ref": event.host_event_ref,
                    "campaign_id": str(campaign.id),
                    "reason": "sold_out",
                    "item_ids": [str(item.id) for item in paused],
                },
                now=now,
            )
        if campaign.status == CampaignStatus.ACTIVE:
            # The agent proposes a sold-out replacement for the paused last-call (FR-19).
            await triggers.enqueue(rt, session, campaign.id, AgentTrigger.SOLD_OUT, now)
    await session.flush()
    await _notify_published_affected(
        session, event, items, change=EventChangeType.SOLD_OUT, changed=[], now=now
    )


async def _campaigns_and_items(
    session: AsyncSession, event_id: uuid.UUID
) -> tuple[Sequence[Campaign], Sequence[CampaignItem]]:
    """The event's campaigns and all their items, locked for the rest of the transaction."""
    campaigns = (
        await session.scalars(
            select(Campaign)
            .where(Campaign.event_id == event_id)
            .order_by(Campaign.created_at, Campaign.id)
            .with_for_update()
        )
    ).all()
    if not campaigns:
        return campaigns, []
    items = (
        await session.scalars(
            select(CampaignItem)
            .where(CampaignItem.campaign_id.in_([campaign.id for campaign in campaigns]))
            .order_by(CampaignItem.created_at, CampaignItem.id)
            .with_for_update()
        )
    ).all()
    return campaigns, items


async def _notify_published_affected(
    session: AsyncSession,
    event: Event,
    items: Sequence[CampaignItem],
    *,
    change: EventChangeType,
    changed: Sequence[str],
    now: datetime,
) -> None:
    """Tell the host which already-published items a change affects (FR-6).

    They are never edited or deleted automatically. An item being sent at this moment
    (`publishing`) is included: it is past the point where promo-tor can stop it.
    """
    affected = [
        item
        for item in items
        if lifecycle.is_publishable(item)
        and lifecycle.status_of(item) in (ItemStatus.PUBLISHED, ItemStatus.PUBLISHING)
        and (change != EventChangeType.UPDATED or set(item.depends_on) & set(changed))
    ]
    if not affected:
        return
    await outbound.enqueue(
        session,
        organisation_id=event.organisation_id,
        event_type=WebhookEventType.PUBLISHED_ITEMS_AFFECTED,
        payload={
            "host_event_ref": event.host_event_ref,
            "change": change.value,
            "changed_facts": list(changed),
            "items": [outbound.item_payload(item, event.host_event_ref) for item in affected],
        },
        now=now,
    )
