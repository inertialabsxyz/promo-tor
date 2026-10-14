"""Helpers for the X channel and OAuth tests (Phase A.5).

A test module that talks to X overrides the `settings` fixture with `x_settings(settings)` and
the `transport` fixture with `x_transport`, so the adapter's and the OAuth provider's requests
reach `FakeX` (architecture §17).
"""

import re
from typing import Any

import httpx
from pydantic import SecretStr

from promotor.config import Settings
from promotor.db.models import Connection
from promotor.runtime import Runtime
from promotor.schemas.enums import ConnectionChannel
from tests.fakes import x as fake_x
from tests.fakes.host import FakeHost
from tests.fakes.promokit import FakePromoKit
from tests.fakes.x import FakeX
from tests.helpers import Org, find_item
from tests.scheduling import approve_and_publish_now

REDIRECT_BASE = "https://promotor.test"
CALLBACK_PATH = "/v1/connections/x/oauth/callback"
REDIRECT_URI = REDIRECT_BASE + CALLBACK_PATH
SCOPES = ["tweet.read", "tweet.write", "users.read", "offline.access"]


def x_settings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "x_client_id": fake_x.CLIENT_ID,
            "x_client_secret": SecretStr(fake_x.CLIENT_SECRET),
            "oauth_redirect_base_url": REDIRECT_BASE,
        }
    )


def x_transport(promokit: FakePromoKit, host: FakeHost, x: FakeX) -> httpx.MockTransport:
    """Routes outbound HTTP to the fakes; any other destination fails the test."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "promokit.test":
            return promokit.handle(request)
        if request.url.host == "host.test":
            return host.handle(request)
        if request.url.host == fake_x.API_HOST:
            return x.handle(request)
        raise AssertionError(f"unexpected outbound request to {request.url}")

    return httpx.MockTransport(handler)


async def start_oauth(
    client: httpx.AsyncClient, org: Org, channel: str = "x", return_url: str | None = None
) -> httpx.Response:
    body = {"return_url": return_url} if return_url is not None else None
    return await client.post(
        f"/v1/connections/{channel}/oauth/start", headers=org.headers, json=body
    )


def state_of(authorization_url: str) -> str:
    return httpx.URL(authorization_url).params["state"]


async def callback(
    client: httpx.AsyncClient, state: str, code: str, channel: str = "x"
) -> httpx.Response:
    """X's redirect back to promo-tor: it carries no API key."""
    return await client.get(
        f"/v1/connections/{channel}/oauth/callback", params={"state": state, "code": code}
    )


_RESULT = re.compile(r'<code id="result">([a-z_]+)</code>')


def result_of(response: httpx.Response) -> str:
    """The result of a callback: the `result` of the redirect to the return address, or the
    code on the callback's page (architecture §13)."""
    if response.status_code == 303:
        return httpx.URL(response.headers["location"]).params["result"]
    assert response.headers["content-type"].startswith("text/html"), response.text
    found = _RESULT.search(response.text)
    assert found is not None, response.text
    return found.group(1)


async def connection_of(client: httpx.AsyncClient, org: Org, channel: str) -> dict[str, Any]:
    """The organisation's connection of `channel`, as `GET /v1/connections` gives it."""
    listed = (await client.get("/v1/connections", headers=org.headers)).json()["connections"]
    [connection] = [c for c in listed if c["channel"] == channel]
    body: dict[str, Any] = connection
    return body


async def connect_x(client: httpx.AsyncClient, org: Org, x: FakeX) -> dict[str, Any]:
    """The whole round trip: start, the user grants access at X, X redirects back."""
    started = await start_oauth(client, org)
    assert started.status_code == 200, started.text
    url = started.json()["authorization_url"]
    response = await callback(client, state_of(url), x.authorize(url))
    assert response.status_code == 200, response.text
    assert result_of(response) == "connected"
    return await connection_of(client, org, "x")


async def x_connection(rt: Runtime, org: Org) -> Connection | None:
    from sqlalchemy import select

    async with rt.sessionmaker() as session:
        return await session.scalar(
            select(Connection).where(
                Connection.organisation_id == org.id,
                Connection.channel == ConnectionChannel.X.value,
            )
        )


def x_item(campaign: dict[str, Any], variant: str = "announce") -> dict[str, Any]:
    return find_item(campaign, "social", "x", variant)


async def edit_text(client: httpx.AsyncClient, org: Org, item_id: str, text: str) -> httpx.Response:
    return await client.put(
        f"/v1/items/{item_id}/content", json={"content": {"text": text}}, headers=org.headers
    )


async def post_due(
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    *,
    variant: str = "announce",
    text: str | None = None,
) -> dict[str, Any]:
    """The campaign's X post of this variant — with `text`, if given — approved and due now."""
    item = x_item(campaign, variant)
    if text is not None:
        edited = await edit_text(client, org, item["id"], text)
        assert edited.status_code == 200, edited.text
        item = edited.json()
    return await approve_and_publish_now(client, org, item)
