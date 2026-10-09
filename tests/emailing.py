"""Helpers for the email channel and connection tests (Phase A.4).

A test module that talks to Resend overrides the `transport` fixture with `resend_transport`, so
the adapter's requests reach `FakeResend` (architecture §17).
"""

from typing import Any

import httpx

from tests.fakes import resend as fake_resend
from tests.fakes.host import FakeHost
from tests.fakes.promokit import FakePromoKit
from tests.fakes.resend import FakeResend
from tests.helpers import Org

API_KEY = fake_resend.API_KEY
FROM_ADDRESS = "The Centre <news@centre.test>"
MERGE_TAG = "{{{RESEND_UNSUBSCRIBE_URL}}}"
# What a placeholder in the text of an English body becomes (architecture §5).
UNSUBSCRIBE_LINK = f'<a href="{MERGE_TAG}">Unsubscribe</a>'


def resend_transport(
    promokit: FakePromoKit, host: FakeHost, resend: FakeResend
) -> httpx.MockTransport:
    """Routes outbound HTTP to the fakes; any other destination fails the test."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "promokit.test":
            return promokit.handle(request)
        if request.url.host == "host.test":
            return host.handle(request)
        if request.url.host == fake_resend.HOST and request.url.scheme == "https":
            return resend.handle(request)
        raise AssertionError(f"unexpected outbound request to {request.url}")

    return httpx.MockTransport(handler)


async def put_email_connection(
    client: httpx.AsyncClient, org: Org, body: dict[str, Any]
) -> httpx.Response:
    return await client.put("/v1/connections/email", json=body, headers=org.headers)


async def connect_email(
    client: httpx.AsyncClient,
    org: Org,
    *,
    api_key: str = API_KEY,
    from_address: str = FROM_ADDRESS,
) -> dict[str, Any]:
    response = await put_email_connection(
        client, org, {"api_key": api_key, "from_address": from_address}
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def list_connections(client: httpx.AsyncClient, org: Org) -> list[dict[str, Any]]:
    response = await client.get("/v1/connections", headers=org.headers)
    assert response.status_code == 200, response.text
    connections: list[dict[str, Any]] = response.json()["connections"]
    return connections
