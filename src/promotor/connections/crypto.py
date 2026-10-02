"""Credential encryption with `MultiFernet` (architecture §13; NFR-3). Owner: Phase A.4.

`Settings.credentials_encryption_keys` lists the Fernet keys newest first. A credential is
encrypted under the first and decrypted with whichever one fits, so a key is rotated by putting a
new one in front and keeping the old one for as long as anything is still encrypted under it.
"""

import json
from collections.abc import Mapping
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from promotor.auth import EncryptionNotConfigured
from promotor.config import Settings
from promotor.observability import register_secret


class CredentialsUnreadable(RuntimeError):
    """A stored credential cannot be decrypted with any configured key."""


def _fernet(settings: Settings) -> MultiFernet:
    keys = settings.encryption_keys()
    if not keys:
        raise EncryptionNotConfigured("PROMOTOR_CREDENTIALS_ENCRYPTION_KEYS is not set")
    return MultiFernet([Fernet(key.encode("ascii")) for key in keys])


def _register(value: Any) -> None:
    """Mask every string in a credential wherever it later appears in a log record (EV-9)."""
    if isinstance(value, str):
        register_secret(value)
    elif isinstance(value, Mapping):
        for item in value.values():
            _register(item)
    elif isinstance(value, list | tuple):
        for item in value:
            _register(item)


def encrypt_credentials(settings: Settings, credentials: Mapping[str, Any]) -> str:
    """Ciphertext for `connections.credentials_enc`, under the newest key."""
    _register(credentials)
    plaintext = json.dumps(dict(credentials), separators=(",", ":"), sort_keys=True)
    return _fernet(settings).encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_credentials(settings: Settings, ciphertext: str) -> dict[str, Any]:
    """The credentials in `ciphertext`, decrypted with any configured key."""
    try:
        plaintext = _fernet(settings).decrypt(ciphertext.encode("ascii"))
    except InvalidToken:
        raise CredentialsUnreadable(
            "a stored credential cannot be decrypted with the configured keys"
        ) from None
    credentials: dict[str, Any] = json.loads(plaintext)
    _register(credentials)
    return credentials
