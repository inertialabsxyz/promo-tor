"""Proposals: create, accept, reject, expire (architecture §14.4; FR-17 to FR-19). Owner: Phase A.7.

`agent/` may import only `create` from this module (architecture §3.2).

A proposal changes nothing until staff accept it. Acceptance applies it as the acting user through
the same operations staff use — add an item, add a version, approve against a content hash, set a
slot, pause, cancel — so the result follows the normal pipeline (FR-18, EV-12).
"""

import json
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import structlog
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from promotor import hashing
from promotor.api.errors import Conflict, NotFound, ValidationFailed
from promotor.approvals import service as approvals
from promotor.audit import service as audit
from promotor.auth import SYSTEM_ACTOR, Actor
from promotor.campaigns import lifecycle
from promotor.campaigns import service as campaigns
from promotor.channels import registry
from promotor.db.models import Campaign, CampaignItem, Event, Proposal
from promotor.db.session import session_scope
from promotor.observability import PROPOSALS
from promotor.runtime import Runtime
from promotor.scheduler import service as scheduler
from promotor.schemas.common import has_unstorable_text
from promotor.schemas.content import edit_model, uses_poster
from promotor.schemas.enums import (
    ActorType,
    CampaignStatus,
    EventStatus,
    ItemKind,
    ItemStatus,
    Platform,
    ProposalKind,
    ProposalStatus,
    Variant,
    VersionSource,
    WebhookEventType,
)
from promotor.webhooks import outbound

log = structlog.get_logger(__name__)

EXPIRE_BATCH_SIZE = 200
MAX_RATIONALE_LENGTH = 4000
MAX_EVIDENCE_BYTES = 20_000

# Why a proposal is no longer fresh (`expire_reason`, and the detail of a `409` on accept).
STALE_EVENT_CANCELLED = "event_cancelled"
STALE_KILL_SWITCH = "kill_switch"
STALE_FACTS_CHANGED = "facts_changed"
STALE_EVENT_SOLD_OUT = "event_sold_out"
STALE_SLOT_PASSED = "slot_passed"
STALE_TARGET_PUBLISHED = "target_published"
STALE_TARGET_CANCELLED = "target_cancelled"
STALE_BASE_CONTENT_CHANGED = "base_content_changed"
STALE_BASE_SLOT_CHANGED = "base_slot_changed"

CONTENT_KINDS: frozenset[ProposalKind] = frozenset({ProposalKind.NEW_POST, ProposalKind.REWRITE})


# --- Lookups ----------------------------------------------------------------------------------


async def get(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    proposal_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> Proposal:
    statement = (
        select(Proposal)
        .join(Campaign, Campaign.id == Proposal.campaign_id)
        .where(Proposal.id == proposal_id, Campaign.organisation_id == organisation_id)
    )
    if for_update:
        statement = statement.with_for_update(of=Proposal).execution_options(populate_existing=True)
    proposal = await session.scalar(statement)
    if proposal is None:
        raise NotFound("proposal_not_found", {"proposal_id": str(proposal_id)})
    return proposal


async def list_for_campaign(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    campaign_id: uuid.UUID,
    *,
    status: ProposalStatus | None = None,
) -> Sequence[Proposal]:
    """The campaign's proposals, oldest first."""
    campaign = await campaigns.get_campaign(session, organisation_id, campaign_id)
    statement = select(Proposal).where(Proposal.campaign_id == campaign.id)
    if status is not None:
        statement = statement.where(Proposal.status == status.value)
    return (await session.scalars(statement.order_by(Proposal.created_at, Proposal.id))).all()


# --- Content ----------------------------------------------------------------------------------


async def _stored_content(
    session: AsyncSession,
    campaign_id: uuid.UUID,
    kind: str,
    platform: str | None,
    content: Mapping[str, Any],
    carry: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Proposed or staff-edited content, in the form the item would store it.

    The caller gives what staff may edit (`schemas/content.py`). `poster_sha256`,
    `template_version`, `facts` and `locale` are set here, never by the caller: carried over
    from `carry` — the target's current content, or on accept the proposed content staff were
    shown — or, for a new post with nothing to carry from, taken from the campaign's poster.
    """
    model = edit_model(kind, platform)
    if model is None:
        raise ValidationFailed(details="the poster is changed by regenerating it")
    try:
        edited = model.model_validate(dict(content)).model_dump(mode="json")
    except ValidationError as exc:
        raise campaigns.InvalidContent(
            details=[
                {"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]}
                for error in exc.errors(
                    include_url=False, include_context=False, include_input=False
                )
            ]
        ) from None
    if uses_poster(kind, platform):
        edited["poster_sha256"] = (
            carry.get("poster_sha256")
            if carry is not None
            else await campaigns.poster_sha256(session, campaign_id)
        )
    if kind == ItemKind.LANDING:
        if carry is None:
            raise Conflict("no_content", "the landing page has no content to rewrite")
        edited["template_version"] = carry["template_version"]
        for name in ("facts", "locale"):
            if name in carry:
                edited[name] = carry[name]
    return campaigns.validate_content(kind, platform, edited)


async def _check_channel_limits(
    rt: Runtime, kind: str, platform: str | None, content: Mapping[str, Any]
) -> None:
    """Refuse content the channel would refuse, so a proposal can always be approved (EV-8)."""
    channel = registry.channel_for(rt, kind, platform)
    if channel is None:
        return
    try:
        violations = await registry.get_adapter(rt, channel).validate(content)
    except NotImplementedError:
        return
    if violations:
        raise Conflict(
            "constraint_violation",
            [
                {"code": violation.code, "message": violation.message, "field": violation.field}
                for violation in violations
            ],
        )


def _proposed_content(proposal: Proposal) -> dict[str, Any]:
    """What staff may edit of the proposed content: the stored form without the fields
    promo-tor sets itself."""
    content = dict(proposal.proposed_content or {})
    content.pop("poster_sha256", None)
    content.pop("template_version", None)
    content.pop("facts", None)
    content.pop("locale", None)
    return content


# --- Create (FR-17) ---------------------------------------------------------------------------


async def create(
    rt: Runtime,
    session: AsyncSession,
    *,
    campaign_id: uuid.UUID,
    agent_run_id: uuid.UUID,
    kind: ProposalKind,
    rationale: str,
    evidence: Mapping[str, Any],
    target_item_id: uuid.UUID | None = None,
    replaces_item_id: uuid.UUID | None = None,
    platform: Platform | None = None,
    proposed_content: Mapping[str, Any] | None = None,
    proposed_scheduled_at: datetime | None = None,
) -> Proposal:
    """Record a proposal with a snapshot of what it was based on. Refused if the campaign is at
    its open-proposal cap or the target is published.

    Nothing else changes: no item, version, approval or slot is touched (D9, EV-11).
    """
    now = rt.clock.now()
    rationale = rationale.strip()
    if not rationale or len(rationale) > MAX_RATIONALE_LENGTH:
        raise ValidationFailed(
            details=f"rationale must be 1 to {MAX_RATIONALE_LENGTH} characters long"
        )
    stored_evidence = dict(evidence)
    if has_unstorable_text(rationale) or has_unstorable_text(stored_evidence):
        raise ValidationFailed(details="text must not contain a NUL or an unpaired surrogate")
    if len(json.dumps(stored_evidence, default=str)) > MAX_EVIDENCE_BYTES:
        raise ValidationFailed(details="evidence is too large")

    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise NotFound("campaign_not_found", {"campaign_id": str(campaign_id)})
    # The event lock puts this in order with event changes and with other proposals for the
    # campaign, so the cap holds and the snapshot is of one consistent state.
    event = await session.scalar(
        select(Event).where(Event.id == campaign.event_id).with_for_update()
    )
    assert event is not None  # campaigns.event_id is a foreign key
    await session.refresh(campaign)
    if campaign.status != CampaignStatus.ACTIVE or event.status == EventStatus.CANCELLED:
        raise Conflict("campaign_cancelled", {"campaign_id": str(campaign.id)})

    open_count = await session.scalar(
        select(func.count())
        .select_from(Proposal)
        .where(Proposal.campaign_id == campaign.id, Proposal.status == ProposalStatus.OPEN.value)
    )
    cap = rt.settings.agent_max_open_proposals
    if (open_count or 0) >= cap:
        raise Conflict("proposal_cap_reached", {"open_proposals": open_count, "max": cap})

    target = await _item_of_campaign(session, campaign, target_item_id, "target_item_id")
    replaced = await _item_of_campaign(session, campaign, replaces_item_id, "replaces_item_id")
    if target is not None:
        _refuse_unless_pending(target, "target")
    slot = proposed_scheduled_at.astimezone(UTC) if proposed_scheduled_at else None
    if slot is not None and slot < now:
        raise ValidationFailed("slot_in_past", {"now": now.isoformat()})

    content: dict[str, Any] | None = None
    if kind == ProposalKind.NEW_POST:
        if target is not None:
            raise ValidationFailed(details="a new post has no target item")
        if platform is None or proposed_content is None or slot is None:
            raise ValidationFailed(details="a new post needs a platform, content and a slot")
        if platform not in registry.enabled_platforms(rt):
            raise Conflict("platform_not_enabled", {"platform": platform.value})
        if replaced is not None:
            _refuse_unless_pending(replaced, "replaced")
            if replaced.kind != ItemKind.SOCIAL or replaced.platform != platform.value:
                raise ValidationFailed(
                    details="the replaced item must be a social post on the same platform"
                )
        content = await _stored_content(
            session, campaign.id, ItemKind.SOCIAL.value, platform.value, proposed_content, None
        )
        await _check_channel_limits(rt, ItemKind.SOCIAL.value, platform.value, content)
    else:
        if target is None:
            raise ValidationFailed(details=f"a {kind.value} proposal needs a target item")
        if replaced is not None or platform is not None:
            raise ValidationFailed(details="only a new post has a platform or replaces an item")
        if kind == ProposalKind.REWRITE:
            if proposed_content is None or slot is not None:
                raise ValidationFailed(details="a rewrite needs content and has no slot")
            current = await campaigns.current_version(session, target)
            content = await _stored_content(
                session,
                campaign.id,
                target.kind,
                target.platform,
                proposed_content,
                current.content if current is not None else None,
            )
            if current is not None and current.content_hash == hashing.content_hash(content):
                raise ValidationFailed(details="the rewrite is identical to the current content")
            await _check_channel_limits(rt, target.kind, target.platform, content)
        elif kind == ProposalKind.RESCHEDULE:
            if proposed_content is not None or slot is None:
                raise ValidationFailed(details="a reschedule needs a slot and has no content")
            if slot == target.scheduled_at:
                raise ValidationFailed(details="the item already has this slot")
        else:
            if proposed_content is not None or slot is not None:
                raise ValidationFailed(details="a pause has no content and no slot")
            if lifecycle.status_of(target) not in lifecycle.PAUSABLE_STATUSES:
                raise Conflict("not_pausable", {"item_id": str(target.id), "status": target.status})

    proposal = Proposal(
        id=uuid.uuid4(),
        campaign_id=campaign.id,
        agent_run_id=agent_run_id,
        kind=kind.value,
        status=ProposalStatus.OPEN.value,
        target_item_id=target.id if target else None,
        replaces_item_id=replaced.id if replaced else None,
        platform=platform.value if platform else None,
        proposed_content=content,
        proposed_content_hash=hashing.content_hash(content) if content is not None else None,
        proposed_scheduled_at=slot,
        rationale=rationale,
        evidence=stored_evidence,
        base_version_id=target.current_version_id if target else None,
        base_scheduled_at=target.scheduled_at if target else None,
        facts_version=event.facts_version,
        event_status=event.status,
        created_at=now,
    )
    session.add(proposal)
    await session.flush()
    await audit.record(
        session,
        organisation_id=campaign.organisation_id,
        campaign_id=campaign.id,
        item_id=proposal.target_item_id,
        action="proposal.created",
        actor=Actor(ActorType.AGENT, str(agent_run_id)),
        at=now,
        detail=_audit_detail(proposal),
    )
    await outbound.enqueue(
        session,
        organisation_id=campaign.organisation_id,
        event_type=WebhookEventType.PROPOSAL_CREATED,
        payload=_webhook_payload(proposal, event.host_event_ref),
        now=now,
    )
    PROPOSALS.labels(outcome="created").inc()
    log.info("proposal_created", proposal_id=str(proposal.id), kind=proposal.kind)
    return proposal


async def _item_of_campaign(
    session: AsyncSession, campaign: Campaign, item_id: uuid.UUID | None, field: str
) -> CampaignItem | None:
    if item_id is None:
        return None
    item = await session.get(CampaignItem, item_id)
    if item is None or item.campaign_id != campaign.id:
        raise NotFound("item_not_found", {field: str(item_id)})
    await session.refresh(item)
    if not lifecycle.is_publishable(item):
        raise ValidationFailed(details="the poster asset is not published, so not proposed for")
    return item


def _refuse_unless_pending(item: CampaignItem, role: str) -> None:
    """Proposals never target already-published items (FR-17)."""
    if lifecycle.status_of(item) == ItemStatus.PUBLISHED:
        raise Conflict(f"{role}_published", {"item_id": str(item.id)})
    if not lifecycle.is_pending(item):
        raise Conflict(f"{role}_not_pending", {"item_id": str(item.id), "status": item.status})


def _audit_detail(proposal: Proposal) -> dict[str, Any]:
    return {
        "proposal_id": str(proposal.id),
        "kind": proposal.kind,
        "status": proposal.status,
        "agent_run_id": str(proposal.agent_run_id) if proposal.agent_run_id else None,
        "replaces_item_id": str(proposal.replaces_item_id) if proposal.replaces_item_id else None,
        "proposed_content_hash": proposal.proposed_content_hash,
    }


def _webhook_payload(proposal: Proposal, host_event_ref: str) -> dict[str, Any]:
    """A proposal as a notification describes it: IDs, statuses and times only (§8.2)."""
    slot = proposal.proposed_scheduled_at
    return {
        "proposal_id": str(proposal.id),
        "campaign_id": str(proposal.campaign_id),
        "host_event_ref": host_event_ref,
        "kind": proposal.kind,
        "status": proposal.status,
        "target_item_id": str(proposal.target_item_id) if proposal.target_item_id else None,
        "replaces_item_id": str(proposal.replaces_item_id) if proposal.replaces_item_id else None,
        "platform": proposal.platform,
        "proposed_scheduled_at": slot.isoformat() if slot else None,
        "expire_reason": proposal.expire_reason,
    }


# --- Freshness (EV-13) ------------------------------------------------------------------------


def stale_reason(
    proposal: Proposal,
    campaign: Campaign,
    event: Event,
    target: CampaignItem | None,
    now: datetime,
) -> str | None:
    """Why an open proposal is no longer fresh, or None if it still is (architecture §14.4)."""
    if event.status == EventStatus.CANCELLED or campaign.status == CampaignStatus.CANCELLED:
        return STALE_EVENT_CANCELLED
    if campaign.kill_switch_at is not None and proposal.created_at <= campaign.kill_switch_at:
        return STALE_KILL_SWITCH
    if event.facts_version != proposal.facts_version:
        return STALE_FACTS_CHANGED
    if event.status != proposal.event_status:
        # An event only ever leaves `active` for `sold_out` or `cancelled`. The sold-out
        # replacement is raised after the sell-out, so its snapshot is already `sold_out`.
        return STALE_EVENT_SOLD_OUT
    if proposal.proposed_scheduled_at is not None and proposal.proposed_scheduled_at < now:
        return STALE_SLOT_PASSED
    if proposal.target_item_id is not None:
        if target is None or lifecycle.status_of(target) == ItemStatus.CANCELLED:
            return STALE_TARGET_CANCELLED
        if not lifecycle.is_pending(target):
            # `published`, or `publishing`: past the point where a change could still apply.
            return STALE_TARGET_PUBLISHED
        if target.current_version_id != proposal.base_version_id:
            return STALE_BASE_CONTENT_CHANGED
        if target.scheduled_at != proposal.base_scheduled_at:
            return STALE_BASE_SLOT_CHANGED
    return None


async def expire_stale(rt: Runtime, now: datetime) -> None:
    """Periodic task: mark open proposals that are no longer fresh as `expired`."""
    async with session_scope(rt.sessionmaker) as session:
        proposals = (
            await session.scalars(
                select(Proposal)
                .where(Proposal.status == ProposalStatus.OPEN.value)
                .order_by(Proposal.created_at, Proposal.id)
                .limit(EXPIRE_BATCH_SIZE)
                .with_for_update(skip_locked=True)
            )
        ).all()
        for proposal in proposals:
            campaign = await session.get_one(Campaign, proposal.campaign_id)
            event = await session.get_one(Event, campaign.event_id)
            target = (
                await session.get(CampaignItem, proposal.target_item_id)
                if proposal.target_item_id
                else None
            )
            reason = stale_reason(proposal, campaign, event, target, now)
            if reason is None:
                continue
            proposal.status = ProposalStatus.EXPIRED.value
            proposal.expire_reason = reason
            await audit.record(
                session,
                organisation_id=campaign.organisation_id,
                campaign_id=campaign.id,
                item_id=proposal.target_item_id,
                action="proposal.expired",
                actor=SYSTEM_ACTOR,
                at=now,
                detail={**_audit_detail(proposal), "expire_reason": reason},
            )
            await outbound.enqueue(
                session,
                organisation_id=campaign.organisation_id,
                event_type=WebhookEventType.PROPOSAL_EXPIRED,
                payload=_webhook_payload(proposal, event.host_event_ref),
                now=now,
            )
            PROPOSALS.labels(outcome="expired").inc()
            log.info("proposal_expired", proposal_id=str(proposal.id), reason=reason)


# --- Review (FR-18) ---------------------------------------------------------------------------


async def _lock_for_review(
    rt: Runtime, session: AsyncSession, organisation_id: uuid.UUID, proposal_id: uuid.UUID
) -> tuple[Proposal, Campaign, Event]:
    """The proposal with its campaign and event, locked in the order used everywhere: event
    first. The event lock serialises a review against a concurrent event change."""
    found = await get(rt, session, organisation_id, proposal_id)
    campaign = await session.get_one(Campaign, found.campaign_id)
    event = await session.scalar(
        select(Event)
        .where(Event.id == campaign.event_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    assert event is not None  # campaigns.event_id is a foreign key
    await session.refresh(campaign)
    proposal = await get(rt, session, organisation_id, proposal_id, for_update=True)
    if proposal.status != ProposalStatus.OPEN:
        raise Conflict(
            "proposal_not_open", {"proposal_id": str(proposal.id), "status": proposal.status}
        )
    return proposal, campaign, event


async def accept(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    proposal_id: uuid.UUID,
    *,
    content_hash: str | None,
    content: Mapping[str, Any] | None,
    actor: Actor,
) -> Proposal:
    """Apply a fresh proposal as the acting user; a stale one is a `409` (EV-12, EV-13).

    Content is approved through `approvals.approve` with the proposal's `facts_version`, and
    with `allow_sold_out=True`: acceptance is the only way to approve on a sold-out event."""
    if actor.ref is None:
        raise Conflict("approver_required", "accepting a proposal must name who accepts (X-Actor)")
    proposal, campaign, event = await _lock_for_review(rt, session, organisation_id, proposal_id)
    now = rt.clock.now()
    target = (
        await campaigns.get_item(session, organisation_id, proposal.target_item_id, for_update=True)
        if proposal.target_item_id
        else None
    )
    reason = stale_reason(proposal, campaign, event, target, now)
    if reason is not None:
        raise Conflict("proposal_stale", {"proposal_id": str(proposal.id), "reason": reason})

    kind = ProposalKind(proposal.kind)
    accepted_hash: str | None = None
    edited = False
    result: CampaignItem
    if kind in CONTENT_KINDS:
        if content_hash is None:
            raise ValidationFailed(
                "content_hash_required",
                "accepting content must carry the content_hash of what is accepted",
            )
        item_kind = target.kind if target is not None else ItemKind.SOCIAL.value
        item_platform = target.platform if target is not None else proposal.platform
        # What is accepted: the edited content sent with the call, or the proposed content.
        # Either way it is rebuilt the same way — with the poster the proposal showed — so its
        # hash is the hash the item will store.
        accepted = await _stored_content(
            session,
            campaign.id,
            item_kind,
            item_platform,
            content if content is not None else _proposed_content(proposal),
            proposal.proposed_content,
        )
        accepted_hash = hashing.content_hash(accepted)
        edited = accepted_hash != proposal.proposed_content_hash
        if accepted_hash != content_hash:
            raise Conflict(
                "hash_mismatch",
                {"current_content_hash": accepted_hash, "given_content_hash": content_hash},
            )
        if target is None:
            assert proposal.platform is not None and proposal.proposed_scheduled_at is not None
            result = await campaigns.add_item(
                rt,
                session,
                campaign,
                kind=ItemKind.SOCIAL,
                platform=Platform(proposal.platform),
                variant=Variant.EXTRA,
                content=accepted,
                created_by=actor.ref,
                replaces_item_id=proposal.replaces_item_id,
            )
            await scheduler.set_slot(
                rt,
                session,
                organisation_id,
                result.id,
                scheduled_at=proposal.proposed_scheduled_at,
                publish_now=False,
                actor=actor,
            )
        else:
            result = target
            await campaigns.add_version(
                rt, session, target, accepted, source=VersionSource.PROPOSAL, created_by=actor.ref
            )
        # Acceptance is the approval: by the acting user, bound to exactly this hash (EV-12).
        await approvals.approve(
            rt,
            session,
            result,
            content_hash=accepted_hash,
            facts_version=proposal.facts_version,
            actor=actor,
            allow_sold_out=True,
        )
        if proposal.replaces_item_id is not None:
            await _cancel_replaced(rt, session, organisation_id, proposal.replaces_item_id, actor)
    else:
        if content is not None or content_hash is not None:
            raise ValidationFailed(details=f"a {kind.value} proposal carries no content to accept")
        assert target is not None  # `create` requires a target for these kinds
        result = target
        if kind == ProposalKind.RESCHEDULE:
            await scheduler.set_slot(
                rt,
                session,
                organisation_id,
                target.id,
                scheduled_at=proposal.proposed_scheduled_at,
                publish_now=False,
                actor=actor,
            )
        else:
            await scheduler.pause_item(rt, session, organisation_id, target.id, actor)

    proposal.status = ProposalStatus.ACCEPTED.value
    proposal.decided_by = actor.ref
    proposal.decided_at = now
    # A new post has no item until now: record the one acceptance made.
    proposal.target_item_id = result.id
    await audit.record(
        session,
        organisation_id=campaign.organisation_id,
        campaign_id=campaign.id,
        item_id=result.id,
        action="proposal.accepted",
        actor=actor,
        at=now,
        detail={**_audit_detail(proposal), "content_hash": accepted_hash, "edited": edited},
    )
    await session.flush()
    PROPOSALS.labels(outcome="accepted").inc()
    log.info("proposal_accepted", proposal_id=str(proposal.id), item_id=str(result.id))
    return proposal


async def _cancel_replaced(
    rt: Runtime, session: AsyncSession, organisation_id: uuid.UUID, item_id: uuid.UUID, actor: Actor
) -> None:
    """Accepting a replacement cancels the item it replaces (FR-19)."""
    replaced = await campaigns.get_item(session, organisation_id, item_id, for_update=True)
    if lifecycle.status_of(replaced) == ItemStatus.CANCELLED:
        return
    if not lifecycle.is_pending(replaced):
        # It went out after all (staff resumed it): a replacement would be a second post.
        raise Conflict("proposal_stale", {"reason": "replaced_item_published"})
    await scheduler.cancel_item(rt, session, organisation_id, replaced.id, actor)


async def reject(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    proposal_id: uuid.UUID,
    *,
    reason: str | None,
    actor: Actor,
) -> Proposal:
    """Reject an open proposal. The reason is fed back to the agent on later runs (FR-18)."""
    proposal, campaign, _ = await _lock_for_review(rt, session, organisation_id, proposal_id)
    now = rt.clock.now()
    proposal.status = ProposalStatus.REJECTED.value
    proposal.reject_reason = reason.strip() if reason and reason.strip() else None
    proposal.decided_by = actor.ref
    proposal.decided_at = now
    await audit.record(
        session,
        organisation_id=campaign.organisation_id,
        campaign_id=campaign.id,
        item_id=proposal.target_item_id,
        action="proposal.rejected",
        actor=actor,
        at=now,
        detail={**_audit_detail(proposal), "has_reason": proposal.reject_reason is not None},
    )
    await session.flush()
    PROPOSALS.labels(outcome="rejected").inc()
    log.info("proposal_rejected", proposal_id=str(proposal.id))
    return proposal
