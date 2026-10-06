"""The webhook signature (architecture §8, §19 item 60).

Webhooks in both directions carry `X-Promotor-Signature: t=<unix seconds>,v1=<hex>`, where
`v1 = HMAC-SHA256(secret, "<t>.<raw body>")`.

This module imports only the standard library, so that the console (architecture §3.2) can sign
without a database import. `auth.py` uses these names for the api.
"""

import hashlib
import hmac
from datetime import datetime

SIGNATURE_HEADER = "X-Promotor-Signature"


def _signature(secret: str, timestamp: int, body: bytes) -> str:
    message = str(timestamp).encode("ascii") + b"." + body
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def sign(secret: str, body: bytes, now: datetime) -> str:
    """The `X-Promotor-Signature` header value for `body`, signed at `now`."""
    timestamp = int(now.timestamp())
    return f"t={timestamp},v1={_signature(secret, timestamp, body)}"
