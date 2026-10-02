"""Host notifications: the outbox and its delivery (FR-13; architecture §8.2).

An event is written to `webhook_outbox` in the same transaction as the change that caused it, so
a notification exists exactly when its change committed. The worker delivers pending rows with
exponential back-off. Delivery is at-least-once; the body's `id` lets the host de-duplicate.
Payloads carry IDs, statuses and URLs only.
"""

import json
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

import httpx
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from promotor.auth import SIGNATURE_HEADER, EncryptionNotConfigured, decrypt_secret, sign
from promotor.db.models import CampaignItem, Organisation, WebhookOutbox
from promotor.db.session import session_scope
from promotor.observability import WEBHOOK_DELIVERIES
from promotor.runtime import Runtime
from promotor.schemas.enums import OutboxStatus, WebhookEventType

log = structlog.get_logger(__name__)

BATCH_SIZE = 50
DELIVERY_TIMEOUT_SECONDS = 10.0
BACKOFF_BASE_SECONDS = 30
BACKOFF_MAX_SECONDS = 3600
_NOT_CONFIGURED = "no host webhook is configured for the organisation"


def item_payload(item: CampaignItem, host_event_ref: str) -> dict[str, Any]:
    """An item as a notification describes it: IDs, statuses and URLs only."""
    return {
        "item_id": str(item.id),
        "campaign_id": str(item.campaign_id),
        "host_event_ref": host_event_ref,
        "kind": item.kind,
        "platform": item.platform,
        "variant": item.variant,
        "status": item.status,
        "failure_code": item.failure_code,
        "published_ref": item.published_ref,
        "published_url": item.published_url,
    }


async def enqueue(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    event_type: WebhookEventType,
    payload: Mapping[str, Any],
    now: datetime,
) -> WebhookOutbox:
    """Queue a host notification in the caller's transaction."""
    row = WebhookOutbox(
        organisation_id=organisation_id,
        event_type=event_type.value,
        payload=dict(payload),
        status=OutboxStatus.PENDING.value,
        attempts=0,
        next_attempt_at=now,
        created_at=now,
    )
    session.add(row)
    await session.flush()
    return row


def backoff_seconds(attempts: int) -> int:
    """Delay before the next try, after `attempts` failed deliveries: 30s, 60s, 120s … ≤ 1h."""
    return int(min(BACKOFF_BASE_SECONDS * 2 ** max(attempts - 1, 0), BACKOFF_MAX_SECONDS))


def build_body(row: WebhookOutbox) -> bytes:
    """The exact bytes sent to the host, and signed."""
    body = {
        "id": str(row.id),
        "type": row.event_type,
        "created_at": row.created_at.isoformat(),
        "data": row.payload,
    }
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


async def deliver_due(rt: Runtime, now: datetime) -> None:
    """Periodic task: deliver every pending notification whose next attempt is due."""
    async with rt.sessionmaker() as session:
        due = (
            await session.scalars(
                select(WebhookOutbox.id)
                .where(
                    WebhookOutbox.status == OutboxStatus.PENDING.value,
                    WebhookOutbox.next_attempt_at <= now,
                )
                .order_by(WebhookOutbox.next_attempt_at, WebhookOutbox.created_at)
                .limit(BATCH_SIZE)
            )
        ).all()
    for outbox_id in due:
        await _deliver_one(rt, outbox_id, now)


async def _deliver_one(rt: Runtime, outbox_id: uuid.UUID, now: datetime) -> None:
    # One transaction per notification. The row lock is held across the HTTP call, and
    # SKIP LOCKED means a second worker passes over it instead of sending it twice.
    async with session_scope(rt.sessionmaker) as session:
        row = await session.scalar(
            select(WebhookOutbox)
            .where(
                WebhookOutbox.id == outbox_id,
                WebhookOutbox.status == OutboxStatus.PENDING.value,
            )
            .with_for_update(skip_locked=True)
        )
        if row is None:
            return
        organisation = await session.get(Organisation, row.organisation_id)
        error = await _send(rt, organisation, row, now)
        row.attempts += 1
        if error is None:
            row.status = OutboxStatus.DELIVERED.value
            row.delivered_at = now
            row.last_error = None
            outcome = "delivered"
        else:
            row.last_error = error
            if error == _NOT_CONFIGURED or row.attempts >= rt.settings.webhook_max_attempts:
                row.status = OutboxStatus.FAILED.value
                outcome = "failed"
            else:
                row.next_attempt_at = now + timedelta(seconds=backoff_seconds(row.attempts))
                outcome = "retry"
        WEBHOOK_DELIVERIES.labels(outcome=outcome).inc()
        log.info(
            "webhook_delivery",
            outbox_id=str(row.id),
            event_type=row.event_type,
            outcome=outcome,
            attempts=row.attempts,
            error=error,
        )


async def _send(
    rt: Runtime, organisation: Organisation | None, row: WebhookOutbox, now: datetime
) -> str | None:
    """POST one notification. Returns None on a 2xx response, otherwise a short error."""
    if (
        organisation is None
        or not organisation.host_webhook_url
        or not organisation.host_webhook_secret_enc
    ):
        return _NOT_CONFIGURED
    try:
        secret = decrypt_secret(rt.settings, organisation.host_webhook_secret_enc)
    except EncryptionNotConfigured:
        return _NOT_CONFIGURED
    body = build_body(row)
    try:
        response = await rt.http.post(
            organisation.host_webhook_url,
            content=body,
            headers={
                "Content-Type": "application/json",
                SIGNATURE_HEADER: sign(secret, body, now),
            },
            timeout=DELIVERY_TIMEOUT_SECONDS,
        )
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        # A URL httpx cannot use is a failed attempt like any other. If it raised instead, the
        # row would stay first in the queue and stop every organisation's notifications.
        return f"request failed: {type(exc).__name__}"
    if response.is_success:
        return None
    return f"host responded {response.status_code}"
