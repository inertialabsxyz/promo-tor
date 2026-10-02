"""A fake host webhook receiver, served through `httpx.MockTransport`.

It records every delivery, checks the signature the way a real host would, and can be told to
answer with an error status or to be unreachable.
"""

import hashlib
import hmac
import json
from dataclasses import dataclass
from typing import Any

import httpx

WEBHOOK_URL = "https://host.test/promotor/webhooks"


@dataclass
class Delivery:
    body: dict[str, Any]
    raw: bytes
    signature: str | None
    signature_valid: bool


class FakeHost:
    def __init__(self) -> None:
        self.deliveries: list[Delivery] = []
        self.secret: str | None = None
        # Status codes to answer with, one per request; then 200.
        self.statuses: list[int] = []
        self.unreachable = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.unreachable:
            raise httpx.ConnectError("host is down", request=request)
        signature = request.headers.get("x-promotor-signature")
        self.deliveries.append(
            Delivery(
                body=json.loads(request.content),
                raw=request.content,
                signature=signature,
                signature_valid=self._valid(signature, request.content),
            )
        )
        return httpx.Response(self.statuses.pop(0) if self.statuses else 200)

    def _valid(self, header: str | None, body: bytes) -> bool:
        if not header or not self.secret:
            return False
        parts = dict(part.split("=", 1) for part in header.split(","))
        message = parts["t"].encode() + b"." + body
        expected = hmac.new(self.secret.encode(), message, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, parts.get("v1", ""))

    def of_type(self, event_type: str) -> list[dict[str, Any]]:
        return [d.body for d in self.deliveries if d.body["type"] == event_type]
