"""The audit trail (FR-14).

Every approval, publish, failure and cancellation — and every agent run, proposal, acceptance and
rejection — is recorded with who or what triggered it and when. Records are written in the same
transaction as the change they describe.
"""

import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from promotor.auth import Actor
from promotor.db.models import AuditLog
from promotor.schemas.enums import ActorType

DEFAULT_LIMIT = 100
MAX_LIMIT = 500


async def record(
    session: AsyncSession,
    *,
    organisation_id: uuid.UUID,
    action: str,
    actor: Actor,
    at: datetime,
    campaign_id: uuid.UUID | None = None,
    item_id: uuid.UUID | None = None,
    detail: Mapping[str, Any] | None = None,
) -> AuditLog:
    """Append one audit record. `detail` holds IDs, statuses and hashes — never content that
    could be a credential or personal data."""
    entry = AuditLog(
        organisation_id=organisation_id,
        campaign_id=campaign_id,
        item_id=item_id,
        action=action,
        actor_type=actor.type.value,
        actor_ref=actor.ref,
        detail=dict(detail or {}),
        at=at,
    )
    session.add(entry)
    await session.flush()
    return entry


async def query(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    *,
    campaign_id: uuid.UUID | None = None,
    item_id: uuid.UUID | None = None,
    action: str | None = None,
    actor_type: ActorType | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> Sequence[AuditLog]:
    """The organisation's audit records, newest first."""
    statement = select(AuditLog).where(AuditLog.organisation_id == organisation_id)
    if campaign_id is not None:
        statement = statement.where(AuditLog.campaign_id == campaign_id)
    if item_id is not None:
        statement = statement.where(AuditLog.item_id == item_id)
    if action is not None:
        statement = statement.where(AuditLog.action == action)
    if actor_type is not None:
        statement = statement.where(AuditLog.actor_type == actor_type.value)
    if since is not None:
        statement = statement.where(AuditLog.at >= since)
    if until is not None:
        statement = statement.where(AuditLog.at <= until)
    statement = statement.order_by(AuditLog.at.desc(), AuditLog.id.desc())
    statement = statement.limit(min(max(limit, 1), MAX_LIMIT)).offset(max(offset, 0))
    return (await session.scalars(statement)).all()
