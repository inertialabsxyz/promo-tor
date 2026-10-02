"""Shared OAuth helpers and token refresh (architecture §13; FR-7).

Owner: Phase A.5 (the Instagram provider: Phase A.6).
"""

import uuid
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from promotor.auth import Actor
from promotor.db.models import Connection, OAuthState
from promotor.runtime import Runtime
from promotor.schemas.enums import OAuthChannel


# Phase A.5 stub — owner implements
async def start(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    channel: OAuthChannel,
    actor: Actor,
) -> tuple[str, OAuthState]:
    """Begin an OAuth round trip. Returns the authorisation URL and the stored state."""
    raise NotImplementedError("Phase A.5")


# Phase A.5 stub — owner implements
async def complete(
    rt: Runtime, session: AsyncSession, channel: OAuthChannel, *, state: str, code: str
) -> Connection:
    """Finish an OAuth round trip: exchange the code and store the connection. The organisation
    comes from the stored `state`, because the platform's redirect carries no API key."""
    raise NotImplementedError("Phase A.5")


# Phase A.5 stub — owner implements
async def refresh_due(rt: Runtime, now: datetime) -> None:
    """Periodic task: refresh tokens near expiry; a failed refresh marks the connection
    `expired`."""
    raise NotImplementedError("Phase A.5")
