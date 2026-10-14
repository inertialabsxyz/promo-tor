"""The connection store (architecture §13; FR-7). Owner: Phase A.4.

Credentials are encrypted at rest and never returned by the API or written to a log (EV-9).
One connection per organisation per channel. Nothing here is specific to a channel except
`connect_email`: the OAuth flows (A.5, A.6) store what they obtain with `save_connection`, and
every adapter reads its credentials with `load_credentials`.
"""

import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

import structlog
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from promotor.api.errors import NotFound, ValidationFailed
from promotor.audit import service as audit
from promotor.auth import SYSTEM_ACTOR, Actor
from promotor.channels.base import PermanentError
from promotor.connections import crypto
from promotor.db.models import Connection
from promotor.observability import register_secret
from promotor.runtime import Runtime
from promotor.schemas.enums import (
    ConnectionChannel,
    ConnectionStatus,
    FailureCode,
    WebhookEventType,
)
from promotor.webhooks import outbound

log = structlog.get_logger(__name__)

_ADDRESS = r"[^\s<>@,;]+@[^\s<>@,;]+\.[^\s<>@,;]+"
# `news@centre.example` or `The Centre <news@centre.example>`, on one line.
_FROM_ADDRESS = re.compile(rf"^(?:{_ADDRESS}|[^<>\r\n]*[^<>\s] <{_ADDRESS}>)$")
# A key goes out in an `Authorization` header: visible ASCII only.
_API_KEY = re.compile(r"[\x21-\x7e]+")


async def list_connections(
    rt: Runtime, session: AsyncSession, organisation_id: uuid.UUID
) -> Sequence[Connection]:
    rows = await session.scalars(
        select(Connection)
        .where(Connection.organisation_id == organisation_id)
        .order_by(Connection.channel)
    )
    return rows.all()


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
    # Before anything can log it: the key is masked from here on (EV-9).
    register_secret(api_key.get_secret_value())
    from_address = from_address.strip()
    key = api_key.get_secret_value().strip()
    if not key:
        raise ValidationFailed(details=[_invalid("api_key", "the API key is empty")])
    if not _API_KEY.fullmatch(key):
        # It could never be sent: the HTTP client refuses the header, and its error quotes it.
        raise ValidationFailed(
            details=[_invalid("api_key", "the API key has a space or a character no key has")]
        )
    if not _FROM_ADDRESS.fullmatch(from_address):
        raise ValidationFailed(
            details=[_invalid("from_address", "not a sender address: use a@b.c or Name <a@b.c>")]
        )
    connection = await save_connection(
        rt,
        session,
        organisation_id,
        ConnectionChannel.EMAIL,
        credentials={"api_key": key},
        # A provider API key carries no scopes.
        scopes=[],
        account_ref=from_address,
        settings={"provider": rt.settings.email_provider, "from_address": from_address},
        expires_at=None,
    )
    await _audit(rt, session, connection, "connection.connected", actor)
    return connection


def _invalid(field: str, message: str) -> dict[str, Any]:
    """One validation detail, in the shape of every other `400` — the value is never echoed."""
    return {"loc": ["body", field], "msg": message, "type": "value_error"}


async def disconnect(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    channel: ConnectionChannel,
    actor: Actor,
) -> None:
    """Remove the connection and its stored credentials. Items due on the channel afterwards
    fail with `connection_missing` (FR-7)."""
    connection = await _get(session, organisation_id, channel, lock=True)
    if connection is None:
        raise NotFound("connection_not_found", {"channel": channel.value})
    await _audit(rt, session, connection, "connection.disconnected", actor)
    await session.delete(connection)
    await session.flush()
    log.info("connection_disconnected", channel=channel.value)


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
    now = rt.clock.now()
    values: dict[str, Any] = {
        "status": ConnectionStatus.CONNECTED.value,
        "credentials_enc": crypto.encrypt_credentials(rt.settings, credentials),
        "scopes": list(scopes),
        "account_ref": account_ref,
        "settings": dict(settings),
        "expires_at": expires_at,
        # New tokens: no refresh is waiting to be tried again.
        "refresh_failures": 0,
        "refresh_retry_at": None,
        "updated_at": now,
    }
    # One statement, so two concurrent connects cannot both insert.
    statement = (
        insert(Connection)
        .values(
            id=uuid.uuid4(),
            organisation_id=organisation_id,
            channel=channel.value,
            created_at=now,
            **values,
        )
        .on_conflict_do_update(index_elements=["organisation_id", "channel"], set_=values)
        .returning(Connection)
    )
    rows = await session.scalars(statement, execution_options={"populate_existing": True})
    connection = rows.one()
    log.info("connection_saved", channel=channel.value)
    return connection


async def load_credentials(
    rt: Runtime, session: AsyncSession, organisation_id: uuid.UUID, channel: ConnectionChannel
) -> tuple[Connection, dict[str, Any]]:
    """The connection and its decrypted credentials, for an adapter. Raises `PermanentError`
    with `connection_missing` or `connection_expired` if it cannot be used."""
    connection = await _get(session, organisation_id, channel)
    if connection is None:
        raise PermanentError(
            FailureCode.CONNECTION_MISSING, f"the {channel.value} channel is not connected"
        )
    if connection.status != ConnectionStatus.CONNECTED:
        raise PermanentError(
            FailureCode.CONNECTION_EXPIRED,
            f"the {channel.value} connection is {connection.status}; connect it again",
        )
    try:
        credentials = crypto.decrypt_credentials(rt.settings, connection.credentials_enc)
    except crypto.CredentialsUnreadable:
        # Encrypted under a key that is no longer configured: only connecting again fixes it.
        log.error("connection_credentials_unreadable", channel=channel.value)
        raise PermanentError(
            FailureCode.CONNECTION_EXPIRED,
            f"the {channel.value} connection can no longer be read; connect it again",
        ) from None
    return connection, credentials


async def record_refresh_failure(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    channel: ConnectionChannel,
    retry_at: datetime,
) -> int:
    """Count a token refresh that failed and can be tried again, and set when it is tried next.
    The connection stays `connected`. Returns the count of failures in a row."""
    connection = await _get(session, organisation_id, channel, lock=True)
    if connection is None:
        return 0
    connection.refresh_failures += 1
    connection.refresh_retry_at = retry_at
    await session.flush()
    return connection.refresh_failures


async def mark_expired(
    rt: Runtime, session: AsyncSession, organisation_id: uuid.UUID, channel: ConnectionChannel
) -> None:
    """Mark a connection `expired` after a refused token refresh (FR-7)."""
    await _mark(rt, session, organisation_id, channel, ConnectionStatus.EXPIRED)


async def mark_revoked(
    rt: Runtime, session: AsyncSession, organisation_id: uuid.UUID, channel: ConnectionChannel
) -> None:
    """Mark a connection `revoked`: the platform says access was withdrawn (FR-7)."""
    await _mark(rt, session, organisation_id, channel, ConnectionStatus.REVOKED)


async def _mark(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    channel: ConnectionChannel,
    status: ConnectionStatus,
) -> None:
    connection = await _get(session, organisation_id, channel, lock=True)
    if connection is None or connection.status == status:
        return
    now = rt.clock.now()
    connection.status = status.value
    connection.updated_at = now
    await _audit(rt, session, connection, f"connection.{status.value}", SYSTEM_ACTOR)
    # The host shows it to staff before a post on the channel fails (FR-13).
    await outbound.enqueue(
        session,
        organisation_id=organisation_id,
        event_type=WebhookEventType.CONNECTION_UNUSABLE,
        payload={"channel": channel.value, "status": status.value},
        now=now,
    )
    log.warning("connection_unusable", channel=channel.value, status=status.value)


async def _get(
    session: AsyncSession,
    organisation_id: uuid.UUID,
    channel: ConnectionChannel,
    *,
    lock: bool = False,
) -> Connection | None:
    statement = select(Connection).where(
        Connection.organisation_id == organisation_id, Connection.channel == channel.value
    )
    if lock:
        statement = statement.with_for_update()
    return await session.scalar(statement)


async def _audit(
    rt: Runtime, session: AsyncSession, connection: Connection, action: str, actor: Actor
) -> None:
    await audit.record(
        session,
        organisation_id=connection.organisation_id,
        action=action,
        actor=actor,
        at=rt.clock.now(),
        detail={"channel": connection.channel},
    )
