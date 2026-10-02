"""API-key auth, webhook signing and verification, and secret encryption.

Architecture §7, §8; NFR-3.

- An API key is shown once when issued; only its SHA-256 is stored.
- Webhooks in both directions carry `X-Promotor-Signature: t=<unix seconds>,v1=<hex>`, where
  `v1 = HMAC-SHA256(secret, "<t>.<raw body>")`.
- Webhook secrets are stored as `MultiFernet` ciphertext, because signing needs the plaintext.
"""

import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from promotor.api.errors import Unauthorized
from promotor.config import Settings
from promotor.db.models import ApiKey, Organisation
from promotor.observability import register_secret
from promotor.schemas.enums import ActorType

API_KEY_PREFIX = "ptk_"
WEBHOOK_SECRET_PREFIX = "whsec_"
SIGNATURE_HEADER = "X-Promotor-Signature"
ACTOR_HEADER = "X-Actor"
MAX_ACTOR_LENGTH = 200


@dataclass(frozen=True)
class Actor:
    """Who or what triggered an action, as recorded in the audit trail (FR-14)."""

    type: ActorType
    # Staff: the host's user reference from `X-Actor` (NFR-4). Agent: the agent run ID.
    ref: str | None = None


SYSTEM_ACTOR = Actor(ActorType.SYSTEM)
HOST_ACTOR = Actor(ActorType.HOST)


@dataclass(frozen=True)
class Principal:
    """The authenticated caller: an organisation, and the staff member it acts for, if any."""

    organisation_id: uuid.UUID
    api_key_id: uuid.UUID
    actor_ref: str | None = None

    @property
    def actor(self) -> Actor:
        return Actor(ActorType.STAFF if self.actor_ref else ActorType.HOST, self.actor_ref)


# --- API keys ---------------------------------------------------------------------------------


def generate_api_key() -> str:
    key = API_KEY_PREFIX + secrets.token_urlsafe(32)
    register_secret(key)
    return key


def hash_api_key(key: str) -> str:
    # The key is 256 bits of randomness, so a plain SHA-256 is enough; no salt or stretching.
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


async def authenticate(session: AsyncSession, authorization: str | None) -> ApiKey:
    """The API key row for an `Authorization` header, or `Unauthorized`."""
    token = bearer_token(authorization)
    if token is None:
        raise Unauthorized("unauthorized", "missing or malformed Authorization header")
    row = await session.scalar(select(ApiKey).where(ApiKey.key_hash == hash_api_key(token)))
    if row is None or row.revoked_at is not None:
        raise Unauthorized("unauthorized", "invalid API key")
    return row


async def issue_api_key(
    session: AsyncSession, organisation_id: uuid.UUID, *, label: str | None, now: datetime
) -> str:
    """Create a key for the organisation and return it. This is the only time it is available."""
    key = generate_api_key()
    session.add(
        ApiKey(
            organisation_id=organisation_id,
            key_hash=hash_api_key(key),
            label=label,
            created_at=now,
        )
    )
    await session.flush()
    return key


# --- Secret encryption ------------------------------------------------------------------------


class EncryptionNotConfigured(RuntimeError):
    """`PROMOTOR_CREDENTIALS_ENCRYPTION_KEYS` is not set."""


def _fernet(settings: Settings) -> MultiFernet:
    keys = settings.encryption_keys()
    if not keys:
        raise EncryptionNotConfigured("PROMOTOR_CREDENTIALS_ENCRYPTION_KEYS is not set")
    return MultiFernet([Fernet(key.encode("ascii")) for key in keys])


def encrypt_secret(settings: Settings, plaintext: str) -> str:
    return _fernet(settings).encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_secret(settings: Settings, ciphertext: str) -> str:
    try:
        plaintext = _fernet(settings).decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except InvalidToken:
        raise EncryptionNotConfigured("a stored secret cannot be decrypted with the keys") from None
    register_secret(plaintext)
    return plaintext


def generate_webhook_secret() -> str:
    secret = WEBHOOK_SECRET_PREFIX + secrets.token_urlsafe(32)
    register_secret(secret)
    return secret


# --- Webhook signatures -----------------------------------------------------------------------


def _signature(secret: str, timestamp: int, body: bytes) -> str:
    message = str(timestamp).encode("ascii") + b"." + body
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def sign(secret: str, body: bytes, now: datetime) -> str:
    """The `X-Promotor-Signature` header value for `body`, signed at `now`."""
    timestamp = int(now.timestamp())
    return f"t={timestamp},v1={_signature(secret, timestamp, body)}"


def verify_signature(
    secret: str, body: bytes, header: str | None, now: datetime, tolerance_seconds: int
) -> bool:
    """True if `header` is a signature of `body` by `secret`, no older than the tolerance."""
    if not header:
        return False
    parts = dict(part.split("=", 1) for part in header.split(",") if "=" in part)
    try:
        timestamp = int(parts["t"].strip())
        given = parts["v1"].strip()
    except (KeyError, ValueError):
        return False
    if abs(int(now.timestamp()) - timestamp) > tolerance_seconds:
        return False
    # Compared as bytes: `compare_digest` refuses a `str` with non-ASCII characters, and a header
    # can carry them.
    expected = _signature(secret, timestamp, body)
    return hmac.compare_digest(expected.encode("ascii"), given.encode("utf-8"))


async def verify_inbound_webhook(
    session: AsyncSession,
    settings: Settings,
    organisation_id: uuid.UUID,
    body: bytes,
    header: str | None,
    now: datetime,
) -> None:
    """Check an inbound host webhook's signature against the organisation's secret (NFR-3)."""
    organisation = await session.get(Organisation, organisation_id)
    if organisation is None or organisation.inbound_webhook_secret_enc is None:
        raise Unauthorized("invalid_signature", "no inbound webhook secret is configured")
    try:
        secret = decrypt_secret(settings, organisation.inbound_webhook_secret_enc)
    except EncryptionNotConfigured:
        raise Unauthorized("invalid_signature", "webhook verification is not configured") from None
    if not verify_signature(
        secret, body, header, now, settings.webhook_signature_tolerance_seconds
    ):
        raise Unauthorized("invalid_signature", "missing, stale or incorrect signature")
