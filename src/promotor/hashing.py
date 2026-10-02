"""Canonical JSON and the content hash approvals are bound to (architecture §5, D2). Frozen.

`content_hash = sha256(canonical_json(content))`. Canonical JSON is UTF-8, keys sorted, no
insignificant whitespace, strings NFC-normalised.
"""

import hashlib
import json
import unicodedata
from collections.abc import Mapping
from typing import Any


def normalise(value: Any) -> Any:
    """Return `value` with every string (keys included) NFC-normalised.

    Raises `ValueError` if two keys of one object collide after normalisation, and `TypeError`
    for a value JSON cannot represent.
    """
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"content keys must be strings, got {type(key).__name__}")
            normal_key = unicodedata.normalize("NFC", key)
            if normal_key in out:
                raise ValueError(f"duplicate key after NFC normalisation: {normal_key!r}")
            out[normal_key] = normalise(item)
        return out
    if isinstance(value, list | tuple):
        return [normalise(item) for item in value]
    raise TypeError(f"content is not JSON-serialisable: {type(value).__name__}")


def canonical_json(content: Mapping[str, Any]) -> bytes:
    """The canonical byte form of an item's content."""
    return json.dumps(
        normalise(content),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def content_hash(content: Mapping[str, Any]) -> str:
    """Hex SHA-256 of the canonical JSON of `content`."""
    return hashlib.sha256(canonical_json(content)).hexdigest()


def sha256_hex(data: bytes) -> str:
    """Hex SHA-256 of raw bytes (poster images are stored by this hash)."""
    return hashlib.sha256(data).hexdigest()
