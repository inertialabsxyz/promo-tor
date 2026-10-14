"""Landing page expiry and cancellation (architecture §12; FR-8, FR-6). Owner: Phase A.3.

A landing page is live from the moment the landing channel records it — just before it uploads
it — until its `hosted_assets` row has `removed_at` set. That happens once: when the event is
cancelled (the page is replaced with a "cancelled" page) or `Settings.landing_expiry_days` after
the event (the page is replaced with an "event has ended" page, or removed, per
`Settings.landing_expiry_action`).

The object is changed before the row is, and each page has its own transaction. If the worker
dies in between, the next tick does the same thing again: every step can be repeated.
"""

import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from promotor import hashing
from promotor.audit import service as audit
from promotor.auth import SYSTEM_ACTOR
from promotor.config import Settings
from promotor.db.models import Campaign, CampaignItem, Event, HostedAsset, Organisation
from promotor.db.session import session_scope
from promotor.hosting import landing
from promotor.hosting.store import AssetStoreError
from promotor.runtime import Runtime
from promotor.schemas.enums import (
    EventStatus,
    HostedAssetKind,
    ItemStatus,
    LandingExpiryAction,
)

log = structlog.get_logger(__name__)


def expiry_time(settings: Settings, event: Mapping[str, Any]) -> datetime | None:
    """When the event's landing page expires: `landing_expiry_days` after its `eventDate`.
    None for an event with no date — its page stays until the event is cancelled."""
    raw = event.get("eventDate")
    if not raw:
        return None
    return datetime.fromisoformat(raw) + timedelta(days=settings.landing_expiry_days)


async def expire_due(rt: Runtime, now: datetime) -> None:
    """Periodic task: replace or remove landing pages whose expiry has passed."""
    async with rt.sessionmaker() as session:
        # Every live landing page is looked at, not only those whose recorded expiry has passed:
        # the event's date may have moved since the page was published, and a page whose event
        # was cancelled may still need its "cancelled" page.
        live = (
            await session.scalars(
                select(HostedAsset.id)
                .where(
                    HostedAsset.removed_at.is_(None),
                    or_(
                        HostedAsset.kind == HostedAssetKind.LANDING.value,
                        (HostedAsset.kind == HostedAssetKind.CANCELLED_PAGE.value)
                        & (HostedAsset.expires_at <= now),
                    ),
                )
                .order_by(HostedAsset.created_at, HostedAsset.id)
            )
        ).all()
    for asset_id in live:
        try:
            async with session_scope(rt.sessionmaker) as session:
                await _expire_one(rt, session, asset_id, now)
        except Exception:
            # One page's failure does not stop the others; the next tick tries it again.
            log.exception("landing_expiry_error", hosted_asset_id=str(asset_id))


async def replace_with_cancelled(
    rt: Runtime, session: AsyncSession, campaign_id: uuid.UUID
) -> None:
    """Called on event cancellation: replace a published landing page with a "cancelled" page."""
    pages = (
        await session.scalars(
            select(HostedAsset)
            .where(
                HostedAsset.campaign_id == campaign_id,
                HostedAsset.kind == HostedAssetKind.LANDING.value,
                HostedAsset.removed_at.is_(None),
            )
            .with_for_update()
        )
    ).all()
    if not pages:
        return
    campaign = await session.get_one(Campaign, campaign_id)
    event = await session.get_one(Event, campaign.event_id)
    now = rt.clock.now()
    for page in pages:
        try:
            await _replace(rt, session, page, campaign, event, HostedAssetKind.CANCELLED_PAGE, now)
        except AssetStoreError as exc:
            # The cancellation itself must not depend on the asset store (EV-5). The page is
            # still live, so `expire_due` replaces it on the next tick.
            log.warning("landing_cancel_deferred", campaign_id=str(campaign_id), error=str(exc))


async def _expire_one(
    rt: Runtime, session: AsyncSession, asset_id: uuid.UUID, now: datetime
) -> None:
    page = await session.scalar(
        select(HostedAsset)
        .where(HostedAsset.id == asset_id, HostedAsset.removed_at.is_(None))
        .with_for_update(skip_locked=True)
    )
    if page is None:
        return
    campaign = await session.get_one(Campaign, page.campaign_id)
    event = await session.get_one(Event, campaign.event_id)
    if page.kind == HostedAssetKind.CANCELLED_PAGE:
        await _remove(rt, session, page, campaign, now)
        return
    if event.status == EventStatus.CANCELLED:
        await _replace(rt, session, page, campaign, event, HostedAssetKind.CANCELLED_PAGE, now)
        return
    due = expiry_time(rt.settings, event.payload)
    if page.expires_at != due:
        page.expires_at = due
    if due is None or due > now:
        return
    if rt.settings.landing_expiry_action == LandingExpiryAction.REMOVE:
        await _remove(rt, session, page, campaign, now)
    else:
        await _replace(rt, session, page, campaign, event, HostedAssetKind.ENDED_PAGE, now)


async def _replace(
    rt: Runtime,
    session: AsyncSession,
    page: HostedAsset,
    campaign: Campaign,
    event: Event,
    kind: HostedAssetKind,
    now: datetime,
) -> None:
    """Put an "event has ended" or "cancelled" page where the landing page was."""
    if not await rt.asset_store.exists(page.key):
        if await _upload_may_follow(session, page):
            # The page was recorded a moment ago and its upload may still land. The record
            # stays, so the next tick finds the page if it does.
            log.info("landing_upload_pending", campaign_id=str(campaign.id), key=page.key)
            return
        # The page was recorded but its upload never went through: there is nothing to replace.
        page.removed_at = now
        log.info("landing_never_uploaded", campaign_id=str(campaign.id), key=page.key)
        return
    cancelled = kind == HostedAssetKind.CANCELLED_PAGE
    render = landing.render_cancelled if cancelled else landing.render_ended
    # The page is not approved: it has the language that the organisation has now (§12).
    organisation = await session.get_one(Organisation, campaign.organisation_id)
    data = render(event.payload, organisation.locale).encode("utf-8")
    await rt.asset_store.put(page.key, data, landing.HTML_CONTENT_TYPE)
    page.removed_at = now
    # An "ended" page stays. So does a "cancelled" page, unless expired pages are removed: then
    # it goes when the landing page would have.
    removes = rt.settings.landing_expiry_action == LandingExpiryAction.REMOVE
    replacement = HostedAsset(
        id=uuid.uuid4(),
        campaign_id=page.campaign_id,
        item_id=page.item_id,
        kind=kind.value,
        key=page.key,
        public_url=page.public_url,
        sha256=hashing.sha256_hex(data),
        expires_at=expiry_time(rt.settings, event.payload) if cancelled and removes else None,
        created_at=now,
    )
    session.add(replacement)
    await _audit(session, page, campaign, "landing.replaced", now, replaced_with=kind.value)
    log.info("landing_replaced", campaign_id=str(campaign.id), key=page.key, kind=kind.value)


async def _upload_may_follow(session: AsyncSession, page: HostedAsset) -> bool:
    """Whether the page's item is being published right now. The landing channel records a page
    before it uploads it, and uploads only while the pipeline holds the item as `publishing`."""
    if page.item_id is None:
        return False
    status = await session.scalar(
        select(CampaignItem.status).where(CampaignItem.id == page.item_id)
    )
    return status == ItemStatus.PUBLISHING


async def _remove(
    rt: Runtime, session: AsyncSession, page: HostedAsset, campaign: Campaign, now: datetime
) -> None:
    await rt.asset_store.delete(page.key)
    page.removed_at = now
    await _audit(session, page, campaign, "landing.removed", now)
    log.info("landing_removed", campaign_id=str(campaign.id), key=page.key)


async def _audit(
    session: AsyncSession,
    page: HostedAsset,
    campaign: Campaign,
    action: str,
    now: datetime,
    **detail: str,
) -> None:
    await audit.record(
        session,
        organisation_id=campaign.organisation_id,
        campaign_id=campaign.id,
        item_id=page.item_id,
        action=action,
        actor=SYSTEM_ACTOR,
        at=now,
        detail={"key": page.key, "public_url": page.public_url, **detail},
    )
