"""Slots, overrides, pause and the kill switch (architecture §10.1; FR-4, FR-12). Owner: Phase A.2.

The three hooks below are called by Phase A.1 code from day one, so their stubs do nothing instead
of raising (architecture §3.1). Everything else raises until A.2 lands.
"""

import uuid
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from promotor.auth import Actor
from promotor.db.models import CampaignItem
from promotor.runtime import Runtime


# Phase A.2 hook — owner implements
async def assign_default_slots(rt: Runtime, session: AsyncSession, campaign_id: uuid.UUID) -> None:
    """Called by campaign creation: give each new item its default slot (§10.1)."""
    return None


# Phase A.2 hook — owner implements
async def recompute_default_slots(rt: Runtime, session: AsyncSession, event_id: uuid.UUID) -> None:
    """Called when `eventDate` changes: recompute `default` slots; overrides survive (§10.1)."""
    return None


# Phase A.2 hook — owner implements
async def on_approved(rt: Runtime, session: AsyncSession, item_id: uuid.UUID) -> None:
    """Called by approval: set an `on_approval` slot to now, and move an item that has a slot to
    `scheduled` (architecture §6)."""
    return None


# Phase A.2 stub — owner implements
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
    """Set or override an item's slot, or publish it now (FR-4)."""
    raise NotImplementedError("Phase A.2")


# Phase A.2 stub — owner implements
async def pause_item(
    rt: Runtime, session: AsyncSession, organisation_id: uuid.UUID, item_id: uuid.UUID, actor: Actor
) -> CampaignItem:
    """Hold an approved or scheduled item."""
    raise NotImplementedError("Phase A.2")


# Phase A.2 stub — owner implements
async def resume_item(
    rt: Runtime, session: AsyncSession, organisation_id: uuid.UUID, item_id: uuid.UUID, actor: Actor
) -> CampaignItem:
    """Release a paused item to the status it was paused from."""
    raise NotImplementedError("Phase A.2")


# Phase A.2 stub — owner implements
async def cancel_item(
    rt: Runtime, session: AsyncSession, organisation_id: uuid.UUID, item_id: uuid.UUID, actor: Actor
) -> CampaignItem:
    """Cancel one unpublished item."""
    raise NotImplementedError("Phase A.2")


# Phase A.2 stub — owner implements
async def cancel_pending_for_event(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    host_event_ref: str,
    actor: Actor,
) -> list[CampaignItem]:
    """Kill switch: cancel every pending item of one event (FR-12). Returns the cancelled items."""
    raise NotImplementedError("Phase A.2")


# Phase A.2 stub — owner implements
async def cancel_pending_for_organisation(
    rt: Runtime, session: AsyncSession, organisation_id: uuid.UUID, actor: Actor
) -> list[CampaignItem]:
    """Kill switch: cancel every pending item of the organisation (FR-12)."""
    raise NotImplementedError("Phase A.2")
