"""The publish pipeline: claim, gate, mark, send, record, recover (architecture §10.2, §10.3).

Owner: Phase A.2. This is the only module that calls `ChannelAdapter.publish` (architecture §3.2).

An item is sent only while it is `publishing`, and it becomes `publishing` only in the
transaction that claimed it with `FOR UPDATE SKIP LOCKED` and passed the gate — so two workers
never send the same item, and nothing is sent without a valid approval (EV-1, EV-6).

When the outcome of a send is unknown (a timeout, a crash) the item stays `publishing`. It is
never re-sent blindly: `recover_stuck` asks the channel first, and every attempt after the first
for the same content does too (§10.3).
"""

import asyncio
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from promotor import hashing
from promotor.agent import triggers
from promotor.approvals import service as approvals
from promotor.audit import service as audit
from promotor.auth import SYSTEM_ACTOR
from promotor.campaigns import lifecycle
from promotor.channels import registry
from promotor.channels.base import (
    ChannelAdapter,
    PermanentError,
    PublishRequest,
    PublishResult,
    TransientError,
)
from promotor.db.models import Campaign, CampaignItem, ContentVersion, Event, PublishAttempt
from promotor.db.session import session_scope
from promotor.observability import (
    ITEMS_FAILED,
    ITEMS_PUBLISHED,
    PUBLISH_LATENCY_SECONDS,
    redact_text,
)
from promotor.runtime import Runtime
from promotor.schemas.enums import (
    AgentTrigger,
    CampaignStatus,
    EventStatus,
    FailureCode,
    ItemKind,
    ItemStatus,
    Platform,
    PublishOutcome,
    Variant,
    WebhookEventType,
)
from promotor.webhooks import outbound

log = structlog.get_logger(__name__)

BATCH_SIZE = 50
MAX_DETAIL_LENGTH = 500
VOID_KILL_SWITCH = "kill_switch"
# The pipeline's own entry in an attempt's checkpoint: the facts the item depends on, as they
# stood when its content was first sent. The adapter never sees it.
FACTS_KEY = "_facts"
_NOT_BUILT = "the channel is not built yet"
_HASH_MISMATCH = "the content does not hash to the approved hash"


@dataclass(frozen=True)
class _Failure:
    """The item cannot be published as it stands."""

    code: FailureCode
    detail: str


@dataclass(frozen=True)
class _Retry:
    """The channel does not have the item; the next tick tries again."""

    detail: str


@dataclass(frozen=True)
class _Claimed:
    """An item this worker marked `publishing`, and what it needs to send it."""

    request: PublishRequest
    adapter: ChannelAdapter
    attempt_id: uuid.UUID
    checkpoint: dict[str, Any]
    approved_hash: str
    # An earlier attempt was made for the same content, so the channel may already have it.
    retry: bool


class DbCheckpoint:
    """A `Checkpoint` stored in the attempt's `checkpoint` column. `save` commits on its own,
    so a step that completed is still recorded if the worker dies in the next one."""

    def __init__(self, rt: Runtime, attempt_id: uuid.UUID, values: Mapping[str, Any]) -> None:
        self._rt = rt
        self._attempt_id = attempt_id
        self._values = {key: value for key, value in values.items() if key != FACTS_KEY}
        self._reserved = {key: value for key, value in values.items() if key == FACTS_KEY}

    @property
    def data(self) -> Mapping[str, Any]:
        return self._values

    async def save(self, **values: Any) -> None:
        self._values.update(values)
        async with session_scope(self._rt.sessionmaker) as session:
            await session.execute(
                update(PublishAttempt)
                .where(PublishAttempt.id == self._attempt_id)
                .values(checkpoint={**self._values, **self._reserved})
            )


async def run_due(rt: Runtime, now: datetime) -> None:
    """Periodic task: publish every item whose slot is due, and recover items left in
    `publishing` (FR-5, EV-6)."""
    await recover_stuck(rt, now)
    async with rt.sessionmaker() as session:
        due = (
            await session.scalars(
                select(CampaignItem.id)
                .where(
                    CampaignItem.status == ItemStatus.SCHEDULED.value,
                    CampaignItem.scheduled_at <= now,
                )
                .order_by(CampaignItem.scheduled_at, CampaignItem.id)
                .limit(BATCH_SIZE)
            )
        ).all()
    for item_id in due:
        try:
            await publish_item(rt, item_id, now)
        except Exception:
            # One item's failure does not stop the others.
            log.exception("publish_item_error", item_id=str(item_id))


async def publish_item(rt: Runtime, item_id: uuid.UUID, now: datetime) -> None:
    """Gate, mark, send and record one claimed item (§10.2 steps 2 to 5)."""
    claimed = await _claim(rt, item_id, now)
    if claimed is None:
        return
    outcome = await _send(rt, claimed)
    if outcome is None:
        # Unknown: the channel may or may not have it. The item stays `publishing` for
        # `recover_stuck`.
        return
    await _record(rt, claimed, outcome)


async def recover_stuck(rt: Runtime, now: datetime) -> None:
    """Reconcile items left in `publishing` longer than the publishing timeout (§10.3)."""
    async with rt.sessionmaker() as session:
        publishing = (
            await session.scalars(
                select(CampaignItem.id)
                .where(CampaignItem.status == ItemStatus.PUBLISHING.value)
                .order_by(CampaignItem.scheduled_at, CampaignItem.id)
                .limit(BATCH_SIZE)
            )
        ).all()
    for item_id in publishing:
        try:
            await _recover_one(rt, item_id, now)
        except Exception:
            log.exception("publish_recovery_error", item_id=str(item_id))


# --- Steps 1 to 3: claim, gate, mark ----------------------------------------------------------


async def _claim(rt: Runtime, item_id: uuid.UUID, now: datetime) -> _Claimed | None:
    """Lock the item if it is still due, check it may be published, and mark it `publishing`.

    Returns None if another worker has it, or if the gate stopped it.
    """
    async with session_scope(rt.sessionmaker) as session:
        item = await session.scalar(
            select(CampaignItem)
            .where(
                CampaignItem.id == item_id,
                CampaignItem.status == ItemStatus.SCHEDULED.value,
                CampaignItem.scheduled_at <= now,
            )
            .with_for_update(skip_locked=True)
        )
        if item is None or item.scheduled_at is None:
            return None
        campaign = await session.get_one(Campaign, item.campaign_id)
        event = await session.get_one(Event, campaign.event_id)
        version = await _current_version(session, item)
        approval = await approvals.valid_approval(session, item)

        # A cancellation or the kill switch cancels every pending item, so a `scheduled` item
        # can only meet either here if it was `publishing` at the time and has come back for
        # another try. It is not sent (EV-5). A `sold_out` event does not block publishing.
        if event.status == EventStatus.CANCELLED or campaign.status == CampaignStatus.CANCELLED:
            await _cancel(
                session, item, campaign, "event_cancelled", approvals.VOID_EVENT_CANCELLED, now
            )
            return None
        if (
            campaign.kill_switch_at is not None
            and approval is not None
            and approval.approved_at <= campaign.kill_switch_at
        ):
            await _cancel(session, item, campaign, "kill_switch", VOID_KILL_SWITCH, now)
            return None

        earlier = (
            await session.scalars(
                select(PublishAttempt)
                .where(PublishAttempt.item_id == item.id)
                .order_by(PublishAttempt.attempt_no.desc())
            )
        ).all()
        key = _idempotency_key(item, version) if version is not None else None
        same_content = [attempt for attempt in earlier if attempt.idempotency_key == key]

        # A fact change voids every pending item's approval, but not that of an item that was
        # `publishing` when it arrived. If that send did not go through, the item is back here
        # with content written from the old facts: it is not sent (D4, EV-4).
        facts = _facts(item, event)
        if same_content:
            sent_with = same_content[0].checkpoint.get(FACTS_KEY, facts)
            changed = sorted(fact for fact in facts if facts[fact] != sent_with.get(fact))
            if changed:
                await _needs_reapproval(session, item, campaign, event, changed, now)
                return None

        late = now - item.scheduled_at
        if late > timedelta(seconds=rt.settings.publish_grace_seconds):
            detail = f"the slot passed {int(late.total_seconds())} seconds ago"
            await _fail(rt, session, item, campaign, event, FailureCode.MISSED_SLOT, detail, now)
            return None
        if approval is None or version is None:
            await _fail(
                rt,
                session,
                item,
                campaign,
                event,
                FailureCode.APPROVAL_INVALID,
                "the item has no valid approval for its current content",
                now,
            )
            return None

        adapter = registry.adapter_for(rt, item)
        try:
            violations = await adapter.validate(version.content)
        except NotImplementedError:
            # As at approval (architecture §11); `publish` will fail the item.
            violations = []
        if violations:
            detail = "; ".join(f"{violation.code}: {violation.message}" for violation in violations)
            await _fail(
                rt, session, item, campaign, event, FailureCode.CONSTRAINT_VIOLATION, detail, now
            )
            return None

        lifecycle.mark_publishing(item)
        request = _request(item, campaign, event, version)
        # A multi-step publish resumes where the last attempt at this content stopped.
        checkpoint = dict(same_content[0].checkpoint) if same_content else {}
        checkpoint.setdefault(FACTS_KEY, facts)
        attempt = PublishAttempt(
            id=uuid.uuid4(),
            item_id=item.id,
            version_id=version.id,
            attempt_no=earlier[0].attempt_no + 1 if earlier else 1,
            idempotency_key=request.idempotency_key,
            checkpoint=checkpoint,
            started_at=rt.clock.now(),
        )
        session.add(attempt)
        return _Claimed(
            request=request,
            adapter=adapter,
            attempt_id=attempt.id,
            checkpoint=checkpoint,
            approved_hash=approval.content_hash,
            retry=bool(same_content),
        )


async def _current_version(session: AsyncSession, item: CampaignItem) -> ContentVersion | None:
    if item.current_version_id is None:
        return None
    return await session.get(ContentVersion, item.current_version_id)


def _idempotency_key(item: CampaignItem, version: ContentVersion) -> str:
    """Identical for every attempt at this version of the item (EV-6)."""
    return f"{item.id}:{version.id}"


def _facts(item: CampaignItem, event: Event) -> dict[str, Any]:
    """The event facts the item depends on, as the event holds them now."""
    return {fact: event.payload.get(fact) for fact in item.depends_on}


def _request(
    item: CampaignItem, campaign: Campaign, event: Event, version: ContentVersion
) -> PublishRequest:
    return PublishRequest(
        item_id=item.id,
        campaign_id=campaign.id,
        organisation_id=campaign.organisation_id,
        kind=ItemKind(item.kind),
        platform=Platform(item.platform) if item.platform else None,
        variant=Variant(item.variant) if item.variant else None,
        content=dict(version.content),
        content_hash=version.content_hash,
        idempotency_key=_idempotency_key(item, version),
        host_event_ref=event.host_event_ref,
        event=dict(event.payload),
        email_list_id=campaign.email_list_id if item.kind == ItemKind.EMAIL else None,
    )


# --- Step 4: send -----------------------------------------------------------------------------


async def _send(rt: Runtime, claimed: _Claimed) -> PublishResult | _Failure | _Retry | None:
    """Hand the approved content to the channel. None means the outcome is unknown."""
    request = claimed.request
    # EV-2: the bytes handed to the adapter are the bytes that were approved.
    if hashing.content_hash(request.content) != claimed.approved_hash:
        return _Failure(FailureCode.APPROVAL_INVALID, _HASH_MISMATCH)
    checkpoint = DbCheckpoint(rt, claimed.attempt_id, claimed.checkpoint)
    try:
        # A send that takes longer than the publishing timeout is abandoned, so one hung
        # channel cannot hold up the tick; recovery then asks the channel what happened.
        async with asyncio.timeout(rt.settings.publishing_timeout_seconds):
            result = None
            if claimed.retry:
                result = await claimed.adapter.reconcile(request, checkpoint)
            if result is None:
                result = await claimed.adapter.publish(request, checkpoint)
        return result
    except NotImplementedError:
        return _Failure(FailureCode.CHANNEL_ERROR, _NOT_BUILT)
    except PermanentError as exc:
        return _Failure(exc.failure_code, str(exc))
    except TransientError as exc:
        return _Retry(str(exc))
    except Exception:
        log.exception(
            "publish_outcome_unknown",
            item_id=str(request.item_id),
            idempotency_key=request.idempotency_key,
        )
        return None


# --- Step 5: record ---------------------------------------------------------------------------


async def _record(
    rt: Runtime, claimed: _Claimed, outcome: PublishResult | _Failure | _Retry
) -> None:
    now = rt.clock.now()
    async with session_scope(rt.sessionmaker) as session:
        item = await session.scalar(
            select(CampaignItem).where(CampaignItem.id == claimed.request.item_id).with_for_update()
        )
        attempt = await session.get(PublishAttempt, claimed.attempt_id)
        if (
            item is None
            or attempt is None
            or lifecycle.status_of(item) != ItemStatus.PUBLISHING
            or attempt.finished_at is not None
        ):
            # Recovery took the item over while this send was still running. If the channel
            # has the post, the next attempt finds it there before it publishes anything.
            log.error("publish_record_superseded", item_id=str(claimed.request.item_id))
            return
        campaign = await session.get_one(Campaign, item.campaign_id)
        event = await session.get_one(Event, campaign.event_id)
        if isinstance(outcome, PublishResult):
            await _published(
                rt, session, item, campaign, event, attempt, outcome, claimed.approved_hash, now
            )
        elif isinstance(outcome, _Failure):
            await _fail(
                rt, session, item, campaign, event, outcome.code, outcome.detail, now, attempt
            )
        else:
            # Back to `scheduled`; the gate fails it once the grace window ends (§10.2).
            lifecycle.return_to_scheduled(item)
            _finish(attempt, PublishOutcome.RETRY, now, outcome.detail)
            log.warning("publish_retry", item_id=str(item.id), error=attempt.error)


def _finish(
    attempt: PublishAttempt, outcome: PublishOutcome, now: datetime, error: str | None = None
) -> None:
    attempt.finished_at = now
    attempt.outcome = outcome.value
    attempt.error = _detail(error) if error else None


def _detail(text: str) -> str:
    """An error as it is stored and shown: bounded, and with anything secret masked (EV-9)."""
    return redact_text(text)[:MAX_DETAIL_LENGTH]


def _channel(rt: Runtime, item: CampaignItem) -> str:
    channel = registry.channel_for(rt, item.kind, item.platform)
    return channel.value if channel else "none"


async def _published(
    rt: Runtime,
    session: AsyncSession,
    item: CampaignItem,
    campaign: Campaign,
    event: Event,
    attempt: PublishAttempt,
    result: PublishResult,
    content_hash: str,
    now: datetime,
) -> None:
    lifecycle.mark_published(item, ref=result.ref, url=result.url, now=now)
    _finish(attempt, PublishOutcome.PUBLISHED, now)
    await audit.record(
        session,
        organisation_id=campaign.organisation_id,
        campaign_id=campaign.id,
        item_id=item.id,
        action="item.published",
        actor=SYSTEM_ACTOR,
        at=now,
        detail={
            "version_id": str(attempt.version_id),
            "content_hash": content_hash,
            "attempt_no": attempt.attempt_no,
            "published_ref": result.ref,
            "published_url": result.url,
        },
    )
    await outbound.enqueue(
        session,
        organisation_id=campaign.organisation_id,
        event_type=WebhookEventType.ITEM_PUBLISHED,
        payload=outbound.item_payload(item, event.host_event_ref),
        now=now,
    )
    review_at = now + timedelta(seconds=rt.settings.agent_post_review_delay_seconds)
    await _enqueue_trigger(rt, session, campaign.id, AgentTrigger.POST_PUBLISHED, review_at)
    channel = _channel(rt, item)
    ITEMS_PUBLISHED.labels(channel=channel).inc()
    if item.scheduled_at is not None:
        latency = max((now - item.scheduled_at).total_seconds(), 0.0)
        PUBLISH_LATENCY_SECONDS.labels(channel=channel).observe(latency)
    log.info("item_published", item_id=str(item.id), channel=channel, published_ref=result.ref)


async def _fail(
    rt: Runtime,
    session: AsyncSession,
    item: CampaignItem,
    campaign: Campaign,
    event: Event,
    code: FailureCode,
    detail: str,
    now: datetime,
    attempt: PublishAttempt | None = None,
) -> None:
    """`scheduled` or `publishing` → `failed`: recorded, reported to the host, and raised with
    the campaign agent."""
    lifecycle.mark_failed(item, code, _detail(detail))
    if attempt is not None:
        _finish(attempt, PublishOutcome.FAILED, now, detail)
    await audit.record(
        session,
        organisation_id=campaign.organisation_id,
        campaign_id=campaign.id,
        item_id=item.id,
        action="item.failed",
        actor=SYSTEM_ACTOR,
        at=now,
        detail={
            "failure_code": code.value,
            "attempt_no": attempt.attempt_no if attempt else None,
        },
    )
    await outbound.enqueue(
        session,
        organisation_id=campaign.organisation_id,
        event_type=WebhookEventType.ITEM_FAILED,
        payload=outbound.item_payload(item, event.host_event_ref),
        now=now,
    )
    await _enqueue_trigger(rt, session, campaign.id, AgentTrigger.PUBLISH_FAILED, now)
    channel = _channel(rt, item)
    ITEMS_FAILED.labels(channel=channel, failure_code=code.value).inc()
    log.warning("item_failed", item_id=str(item.id), channel=channel, failure_code=code.value)


async def _cancel(
    session: AsyncSession,
    item: CampaignItem,
    campaign: Campaign,
    reason: str,
    void_reason: str,
    now: datetime,
) -> None:
    await approvals.void_for_item(session, item.id, reason=void_reason, now=now)
    lifecycle.cancel(item)
    await audit.record(
        session,
        organisation_id=campaign.organisation_id,
        campaign_id=campaign.id,
        item_id=item.id,
        action="item.cancelled",
        actor=SYSTEM_ACTOR,
        at=now,
        detail={"reason": reason},
    )
    log.info("item_cancelled_at_gate", item_id=str(item.id), reason=reason)


async def _needs_reapproval(
    session: AsyncSession,
    item: CampaignItem,
    campaign: Campaign,
    event: Event,
    changed: list[str],
    now: datetime,
) -> None:
    """What event-change intake does to a pending item (architecture §8.1), done here for an
    item that was `publishing` when the change arrived."""
    await approvals.void_for_item(session, item.id, reason=approvals.VOID_FACT_CHANGE, now=now)
    lifecycle.mark_needs_reapproval(item)
    await audit.record(
        session,
        organisation_id=campaign.organisation_id,
        campaign_id=campaign.id,
        item_id=item.id,
        action="item.needs_reapproval",
        actor=SYSTEM_ACTOR,
        at=now,
        detail={"changed_facts": changed, "facts_version": event.facts_version},
    )
    await outbound.enqueue(
        session,
        organisation_id=campaign.organisation_id,
        event_type=WebhookEventType.ITEM_NEEDS_REAPPROVAL,
        payload={**outbound.item_payload(item, event.host_event_ref), "changed_facts": changed},
        now=now,
    )
    log.info("item_needs_reapproval_at_gate", item_id=str(item.id), changed_facts=changed)


async def _enqueue_trigger(
    rt: Runtime,
    session: AsyncSession,
    campaign_id: uuid.UUID,
    trigger: AgentTrigger,
    not_before: datetime,
) -> None:
    """Queue an agent run. In a savepoint, and never raising: an agent failure must not undo or
    block the record of a publish (D9, NFR-8)."""
    try:
        async with session.begin_nested():
            await triggers.enqueue(rt, session, campaign_id, trigger, not_before)
    except Exception:
        log.exception("agent_trigger_error", campaign_id=str(campaign_id), trigger=trigger.value)


# --- Recovery (§10.3) -------------------------------------------------------------------------


async def _recover_one(rt: Runtime, item_id: uuid.UUID, now: datetime) -> None:
    """Ask the channel about an item left in `publishing`. If the channel has it, record it as
    published. If not, return it to `scheduled`, so the same tick publishes it again — through
    the gate, like any other item."""
    async with session_scope(rt.sessionmaker) as session:
        item = await session.scalar(
            select(CampaignItem)
            .where(CampaignItem.id == item_id, CampaignItem.status == ItemStatus.PUBLISHING.value)
            .with_for_update(skip_locked=True)
        )
        if item is None:
            return
        attempt = await session.scalar(
            select(PublishAttempt)
            .where(PublishAttempt.item_id == item.id)
            .order_by(PublishAttempt.attempt_no.desc())
            .limit(1)
        )
        if attempt is None or attempt.finished_at is not None:
            # `publishing` is committed together with its open attempt, so this cannot happen.
            log.error("publishing_item_without_open_attempt", item_id=str(item.id))
            return
        if now - attempt.started_at <= timedelta(seconds=rt.settings.publishing_timeout_seconds):
            return
        campaign = await session.get_one(Campaign, item.campaign_id)
        event = await session.get_one(Event, campaign.event_id)
        version = await session.get_one(ContentVersion, attempt.version_id)
        request = _request(item, campaign, event, version)
        checkpoint = DbCheckpoint(rt, attempt.id, attempt.checkpoint)
        try:
            async with asyncio.timeout(rt.settings.publishing_timeout_seconds):
                result = await registry.adapter_for(rt, item).reconcile(request, checkpoint)
        except NotImplementedError:
            code = FailureCode.CHANNEL_ERROR
            await _fail(rt, session, item, campaign, event, code, _NOT_BUILT, now, attempt)
            return
        except PermanentError as exc:
            await _fail(
                rt, session, item, campaign, event, exc.failure_code, str(exc), now, attempt
            )
            return
        except Exception:
            # Still unknown: leave it `publishing` and ask again on the next tick.
            log.exception("publish_reconcile_error", item_id=str(item.id))
            return
        if result is not None:
            approved_hash = version.content_hash
            await _published(
                rt, session, item, campaign, event, attempt, result, approved_hash, now
            )
            return
        lifecycle.return_to_scheduled(item)
        _finish(attempt, PublishOutcome.RETRY, now, "timed out; the channel does not have it")
        log.warning("publish_recovered_for_retry", item_id=str(item.id))
