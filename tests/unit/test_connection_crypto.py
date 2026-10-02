"""Credential encryption and key rotation (architecture §13; NFR-3)."""

import pytest
from cryptography.fernet import Fernet

from promotor import observability
from promotor.auth import EncryptionNotConfigured
from promotor.config import Settings
from promotor.connections import crypto

CREDENTIALS = {
    "api_key": "re_live_0123456789abcdefghij",
    "nested": {"refresh": "rt_0123456789abcdef"},
}


def _settings(*keys: str) -> Settings:
    return Settings(_env_file=None, credentials_encryption_keys=",".join(keys) or None)  # type: ignore[call-arg]


def _key() -> str:
    return Fernet.generate_key().decode()


def test_credentials_round_trip_and_the_ciphertext_holds_no_plaintext() -> None:
    settings = _settings(_key())
    ciphertext = crypto.encrypt_credentials(settings, CREDENTIALS)
    assert "re_live_0123456789abcdefghij" not in ciphertext
    assert "api_key" not in ciphertext
    assert crypto.decrypt_credentials(settings, ciphertext) == CREDENTIALS


def test_the_same_credentials_never_encrypt_to_the_same_ciphertext() -> None:
    settings = _settings(_key())
    first = crypto.encrypt_credentials(settings, CREDENTIALS)
    assert first != crypto.encrypt_credentials(settings, CREDENTIALS)


def test_a_rotated_key_still_decrypts_what_the_old_key_encrypted() -> None:
    old, new = _key(), _key()
    stored = crypto.encrypt_credentials(_settings(old), CREDENTIALS)

    # Rotation: the new key goes in front, the old one stays behind it.
    rotated = _settings(new, old)
    assert crypto.decrypt_credentials(rotated, stored) == CREDENTIALS


def test_new_credentials_are_encrypted_under_the_newest_key() -> None:
    old, new = _key(), _key()
    stored = crypto.encrypt_credentials(_settings(new, old), CREDENTIALS)

    # The newest key alone reads it; the old key alone does not.
    assert crypto.decrypt_credentials(_settings(new), stored) == CREDENTIALS
    with pytest.raises(crypto.CredentialsUnreadable):
        crypto.decrypt_credentials(_settings(old), stored)


def test_a_credential_whose_key_was_retired_is_unreadable_not_garbage() -> None:
    stored = crypto.encrypt_credentials(_settings(_key()), CREDENTIALS)
    with pytest.raises(crypto.CredentialsUnreadable) as raised:
        crypto.decrypt_credentials(_settings(_key()), stored)
    # The error names neither the ciphertext nor a key.
    assert stored not in str(raised.value)


def test_tampered_ciphertext_is_rejected() -> None:
    settings = _settings(_key())
    stored = crypto.encrypt_credentials(settings, CREDENTIALS)
    tampered = stored[:-4] + ("AAAA" if not stored.endswith("AAAA") else "BBBB")
    with pytest.raises(crypto.CredentialsUnreadable):
        crypto.decrypt_credentials(settings, tampered)


def test_without_encryption_keys_nothing_is_encrypted_or_decrypted() -> None:
    with pytest.raises(EncryptionNotConfigured):
        crypto.encrypt_credentials(_settings(), CREDENTIALS)
    stored = crypto.encrypt_credentials(_settings(_key()), CREDENTIALS)
    with pytest.raises(EncryptionNotConfigured):
        crypto.decrypt_credentials(_settings(), stored)


def test_every_credential_value_is_masked_in_logs_once_it_is_seen() -> None:
    settings = _settings(_key())
    secret, nested = "re_live_zyxwvutsrqponmlkjihg", "rt_zyxwvutsrqponmlk"
    stored = crypto.encrypt_credentials(
        settings, {"api_key": secret, "more": [{"refresh": nested}]}
    )
    line = observability.redact_text(f"resend said no to {secret} and {nested}")
    assert secret not in line and nested not in line
    assert stored  # the ciphertext itself is not a secret value to mask
