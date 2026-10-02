"""The connection store (architecture §13; FR-7). Owner: Phase A.4.

Credentials are encrypted at rest and never returned by the API or written to a log (EV-9).
"""

import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from promotor.auth import Actor
from promotor.db.models import Connection
from promotor.runtime import Runtime
from promotor.schemas.enums import ConnectionChannel


# Phase A.4 stub — owner implements
async def list_connections(
    rt: Runtime, session: AsyncSession, organisation_id: uuid.UUID
) -> Sequence[Connection]:
    raise NotImplementedError("Phase A.4")


# Phase A.4 stub — owner implements
async def connect_email(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    *,
    api_key: SecretStr,
    from_address: str,
    actor: Actor,
) -> Connection:
    """Connect the email provider with an API key and a verified from-address."""
    raise NotImplementedError("Phase A.4")


# Phase A.4 stub — owner implements
async def disconnect(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    channel: ConnectionChannel,
    actor: Actor,
) -> None:
    raise NotImplementedError("Phase A.4")


# Phase A.4 stub — owner implements
async def save_connection(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    channel: ConnectionChannel,
    *,
    credentials: Mapping[str, Any],
    scopes: Sequence[str],
    account_ref: str | None,
    settings: Mapping[str, Any],
    expires_at: datetime | None,
) -> Connection:
    """Create or replace the organisation's connection for a channel (used by the OAuth flows)."""
    raise NotImplementedError("Phase A.4")


# Phase A.4 stub — owner implements
async def load_credentials(
    rt: Runtime, session: AsyncSession, organisation_id: uuid.UUID, channel: ConnectionChannel
) -> tuple[Connection, dict[str, Any]]:
    """The connection and its decrypted credentials, for an adapter. Raises `PermanentError`
    with `connection_missing` or `connection_expired` if it cannot be used."""
    raise NotImplementedError("Phase A.4")


# Phase A.4 stub — owner implements
async def mark_expired(
    rt: Runtime, session: AsyncSession, organisation_id: uuid.UUID, channel: ConnectionChannel
) -> None:
    """Mark a connection `expired` after a failed token refresh (FR-7)."""
    raise NotImplementedError("Phase A.4")
