"""Approve, void and check approvals (FR-3, D2; architecture §5).

An approval is bound to the hash of the exact content approved. It is **valid** when it is not
voided and its hash equals the current version's hash. Any new content version, and any change to
an event fact the item depends on, voids it.
"""

import uuid
from datetime import datetime

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from promotor.api.errors import Conflict
from promotor.audit import service as audit
from promotor.auth import Actor
from promotor.campaigns import lifecycle
from promotor.channels import registry
from promotor.db.models import Approval, Campaign, CampaignItem, ContentVersion, Event
from promotor.runtime import Runtime
from promotor.scheduler import service as scheduler
from promotor.schemas.enums import EventStatus

log = structlog.get_logger(__name__)

VOID_EDITED = "content_changed"
VOID_FACT_CHANGE = "fact_change"
VOID_EVENT_CANCELLED = "event_cancelled"
VOID_SUPERSEDED = "superseded"

# An item has at most one standing (not voided) approval. It sorts first; voided ones follow,
# most recent first.
LATEST_FIRST = (
    Approval.voided_at.is_(None).desc(),
    Approval.approved_at.desc(),
    Approval.voided_at.desc(),
    Approval.id.desc(),
)


async def latest_approval(session: AsyncSession, item_id: uuid.UUID) -> Approval | None:
    """The item's standing approval if it has one, otherwise its most recent voided one."""
    return await session.scalar(
        select(Approval).where(Approval.item_id == item_id).order_by(*LATEST_FIRST).limit(1)
    )


def is_valid(approval: Approval | None, version: ContentVersion | None) -> bool:
    """Not voided, and bound to the current version's hash (architecture §5)."""
    return (
        approval is not None
        and version is not None
        and approval.voided_at is None
        and approval.content_hash == version.content_hash
    )


async def valid_approval(session: AsyncSession, item: CampaignItem) -> Approval | None:
    """The approval that currently allows `item` to be published, if there is one."""
    if item.current_version_id is None:
        return None
    version = await session.get(ContentVersion, item.current_version_id)
    approval = await session.scalar(
        select(Approval).where(Approval.item_id == item.id, Approval.voided_at.is_(None))
    )
    return approval if is_valid(approval, version) else None


async def void_for_item(
    session: AsyncSession, item_id: uuid.UUID, *, reason: str, now: datetime
) -> int:
    """Void every standing approval of the item. Returns how many were voided."""
    result = await session.execute(
        update(Approval)
        .where(Approval.item_id == item_id, Approval.voided_at.is_(None))
        .values(voided_at=now, void_reason=reason)
        .execution_options(synchronize_session="fetch")
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def approve(
    rt: Runtime,
    session: AsyncSession,
    item: CampaignItem,
    *,
    content_hash: str,
    facts_version: int,
    actor: Actor,
    allow_sold_out: bool = False,
    publish_now: bool = False,
) -> Approval:
    """Approve the item's current content for `actor`.

    `content_hash` and `facts_version` are what the approver saw. If the item's content now has
    a different hash, or the event's facts have changed since, the call is a `409` — so nobody
    approves content they have not seen, or content checked against facts that no longer hold.

    Once an event has sold out, nothing more is approved for it directly (`409`). The one way in
    is an accepted proposal — the sold-out replacement (FR-19) — whose acceptance passes
    `allow_sold_out=True`.

    An item whose slot has passed is not approved (`409 slot_passed`): it would stay `approved`
    and never go out. Staff give it a new slot first, or approve it with `publish_now`, which
    makes its slot now (architecture §6).
    """
    if actor.ref is None:
        raise Conflict("approver_required", "an approval must name the approver (X-Actor)")
    if not lifecycle.is_publishable(item):
        raise Conflict("not_approvable", "the poster asset is not approved or published")
    if lifecycle.status_of(item) not in lifecycle.APPROVABLE_STATUSES:
        raise Conflict("not_approvable", {"item_id": str(item.id), "status": item.status})
    version = (
        await session.get(ContentVersion, item.current_version_id)
        if item.current_version_id
        else None
    )
    if version is None:
        raise Conflict("no_content", "the item has no content to approve")
    if version.content_hash != content_hash:
        raise Conflict(
            "hash_mismatch",
            {"current_content_hash": version.content_hash, "given_content_hash": content_hash},
        )
    campaign = await session.get_one(Campaign, item.campaign_id)
    event = await session.get_one(Event, campaign.event_id)
    if event.status == EventStatus.SOLD_OUT and not allow_sold_out:
        raise Conflict("event_sold_out", {"host_event_ref": event.host_event_ref})
    if event.facts_version != facts_version:
        raise Conflict(
            "facts_changed",
            {"current_facts_version": event.facts_version, "given_facts_version": facts_version},
        )
    now = rt.clock.now()
    if not publish_now:
        scheduler.check_slot_not_passed(item, now)

    try:
        violations = await registry.adapter_for(rt, item).validate(version.content)
    except NotImplementedError:
        # The channel is not built yet: treat as "no violations" (architecture §11).
        violations = []
    if violations:
        raise Conflict(
            "constraint_violation",
            [
                {"code": violation.code, "message": violation.message, "field": violation.field}
                for violation in violations
            ],
        )

    await void_for_item(session, item.id, reason=VOID_SUPERSEDED, now=now)
    approval = Approval(
        item_id=item.id,
        version_id=version.id,
        content_hash=version.content_hash,
        approved_by=actor.ref,
        approved_at=now,
    )
    session.add(approval)
    lifecycle.mark_approved(item)
    await session.flush()

    await audit.record(
        session,
        organisation_id=campaign.organisation_id,
        campaign_id=campaign.id,
        item_id=item.id,
        action="item.approved",
        actor=actor,
        at=now,
        detail={
            "version_id": str(version.id),
            "content_hash": version.content_hash,
            "facts_version": event.facts_version,
            **({"publish_now": True} if publish_now else {}),
        },
    )
    # Gives the item its slot, or moves it straight to `scheduled` if it already has one.
    await scheduler.on_approved(rt, session, item.id, publish_now=publish_now)
    await session.flush()
    log.info("item_approved", item_id=str(item.id), content_hash=version.content_hash)
    return approval
