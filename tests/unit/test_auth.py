"""API keys, webhook signatures and secret encryption (architecture §7, §8; NFR-3)."""

import hashlib
import hmac
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.fernet import Fernet

from promotor import auth
from promotor.config import Settings
from promotor.schemas.enums import ActorType

NOW = datetime(2026, 10, 2, 9, 0, tzinfo=UTC)


def _settings(keys: str | None) -> Settings:
    return Settings(_env_file=None, credentials_encryption_keys=keys)  # type: ignore[call-arg]


def test_api_keys_are_random_and_only_their_hash_is_derivable() -> None:
    first, second = auth.generate_api_key(), auth.generate_api_key()
    assert first != second
    assert first.startswith("ptk_") and len(first) > 40
    assert auth.hash_api_key(first) == hashlib.sha256(first.encode()).hexdigest()
    assert first not in auth.hash_api_key(first)


@pytest.mark.parametrize(
    ("header", "token"),
    [
        ("Bearer abc", "abc"),
        ("bearer abc", "abc"),
        ("Bearer   abc  ", "abc"),
        (None, None),
        ("", None),
        ("abc", None),
        ("Basic abc", None),
        ("Bearer ", None),
    ],
)
def test_bearer_token_parsing(header: str | None, token: str | None) -> None:
    assert auth.bearer_token(header) == token


def test_signature_format_and_value() -> None:
    header = auth.sign("s3cret", b'{"a":1}', NOW)
    timestamp = int(NOW.timestamp())
    expected = hmac.new(b"s3cret", f"{timestamp}.".encode() + b'{"a":1}', hashlib.sha256)
    assert header == f"t={timestamp},v1={expected.hexdigest()}"


def test_a_valid_signature_verifies() -> None:
    header = auth.sign("s3cret", b"body", NOW)
    assert auth.verify_signature("s3cret", b"body", header, NOW + timedelta(seconds=299), 300)


@pytest.mark.parametrize(
    "case",
    [
        "wrong_secret",
        "tampered_body",
        "too_old",
        "from_the_future",
        "missing",
        "garbage",
        "non_ascii",
    ],
)
def test_a_bad_signature_is_rejected(case: str) -> None:
    header: str | None = auth.sign("s3cret", b"body", NOW)
    secret, body, now = "s3cret", b"body", NOW
    if case == "wrong_secret":
        secret = "other"
    elif case == "tampered_body":
        body = b"body!"
    elif case == "too_old":
        now = NOW + timedelta(seconds=301)
    elif case == "from_the_future":
        now = NOW - timedelta(seconds=301)
    elif case == "missing":
        header = None
    elif case == "non_ascii":
        # A fresh timestamp, so the comparison itself is reached.
        header = f"t={int(NOW.timestamp())},v1=\u00e9\u00e9"
    else:
        header = "t=abc,v1"
    assert not auth.verify_signature(secret, body, header, now, 300)


def test_secrets_round_trip_through_encryption() -> None:
    settings = _settings(Fernet.generate_key().decode())
    ciphertext = auth.encrypt_secret(settings, "whsec_plain")
    assert "whsec_plain" not in ciphertext
    assert auth.decrypt_secret(settings, ciphertext) == "whsec_plain"


def test_encryption_keys_can_be_rotated() -> None:
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    ciphertext = auth.encrypt_secret(_settings(old), "value")
    # Newest key first; the old key still decrypts what it encrypted.
    assert auth.decrypt_secret(_settings(f"{new},{old}"), ciphertext) == "value"
    with pytest.raises(auth.EncryptionNotConfigured):
        auth.decrypt_secret(_settings(new), ciphertext)


def test_encryption_needs_a_key() -> None:
    with pytest.raises(auth.EncryptionNotConfigured):
        auth.encrypt_secret(_settings(None), "value")


def test_principal_actor_is_staff_only_when_the_host_names_one() -> None:
    import uuid

    ids = {"organisation_id": uuid.uuid4(), "api_key_id": uuid.uuid4()}
    assert auth.Principal(**ids, actor_ref="staff-1").actor == auth.Actor(
        ActorType.STAFF, "staff-1"
    )
    assert auth.Principal(**ids).actor == auth.Actor(ActorType.HOST, None)
