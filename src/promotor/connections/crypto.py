"""Credential encryption with `MultiFernet` (architecture §13; NFR-3). Owner: Phase A.4."""

from collections.abc import Mapping
from typing import Any

from promotor.config import Settings


# Phase A.4 stub — owner implements
def encrypt_credentials(settings: Settings, credentials: Mapping[str, Any]) -> str:
    """Ciphertext for `connections.credentials_enc`, under the newest key."""
    raise NotImplementedError("Phase A.4")


# Phase A.4 stub — owner implements
def decrypt_credentials(settings: Settings, ciphertext: str) -> dict[str, Any]:
    """The credentials in `ciphertext`, decrypted with any configured key."""
    raise NotImplementedError("Phase A.4")
