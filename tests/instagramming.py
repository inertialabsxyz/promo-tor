"""Helpers for the Instagram channel and OAuth tests (Phase A.6).

A test module that talks to Instagram overrides the `settings` fixture with
`instagram_settings(settings)` and the `transport` fixture with `instagram_transport`, and
installs the in-memory asset store with `install_instagram_store`, so the adapter's and the OAuth
provider's requests reach `FakeInstagram` and the poster it downloads comes from the fake store
(architecture §17).
"""

import io
from typing import Any

import httpx
from PIL import Image
from pydantic import SecretStr
from sqlalchemy import select

from promotor.config import Settings
from promotor.db.models import Connection
from promotor.runtime import Runtime
from promotor.schemas.enums import ConnectionChannel
from tests.fakes import instagram as fake_instagram
from tests.fakes.asset_store import PUBLIC_BASE_URL, FakeAssetStore
from tests.fakes.host import FakeHost
from tests.fakes.instagram import FakeInstagram
from tests.fakes.promokit import FakePromoKit
from tests.helpers import Org, find_item
from tests.hosting import install_store
from tests.scheduling import approve_and_publish_now
from tests.xposting import callback, connection_of, result_of, start_oauth, state_of

REDIRECT_BASE = "https://promotor.test"
REDIRECT_URI = REDIRECT_BASE + "/v1/connections/instagram/oauth/callback"
SCOPES = [
    "instagram_business_basic",
    "instagram_business_content_publish",
    "instagram_business_manage_insights",
]
IG_ID = "17841405822304914"
LONG_LIVED_SECONDS = 5183944


def instagram_settings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "instagram_app_id": fake_instagram.APP_ID,
            "instagram_app_secret": SecretStr(fake_instagram.APP_SECRET),
            "oauth_redirect_base_url": REDIRECT_BASE,
            "asset_public_base_url": PUBLIC_BASE_URL,
        }
    )


def instagram_transport(
    promokit: FakePromoKit, host: FakeHost, instagram: FakeInstagram
) -> httpx.MockTransport:
    """Routes outbound HTTP to the fakes; any other destination fails the test."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "promokit.test":
            return promokit.handle(request)
        if request.url.host == "host.test":
            return host.handle(request)
        if request.url.host in fake_instagram.HOSTS:
            return instagram.handle(request)
        raise AssertionError(f"unexpected outbound request to {request.url}")

    return httpx.MockTransport(handler)


def install_instagram_store(rt: Runtime, instagram: FakeInstagram) -> FakeAssetStore:
    """The in-memory asset store, which is also where the fake Instagram downloads images
    from: only an object that is public there can become a post."""
    store = install_store(rt)

    def fetch(url: str) -> bytes | None:
        prefix = store.public_base_url.rstrip("/") + "/"
        if not url.startswith(prefix):
            return None
        stored = store.objects.get(url.removeprefix(prefix))
        return stored.data if stored is not None else None

    instagram.fetch = fetch
    return store


async def connect_instagram(
    client: httpx.AsyncClient, org: Org, instagram: FakeInstagram
) -> dict[str, Any]:
    """The whole round trip: start, the user grants access at Instagram, Instagram redirects
    back."""
    started = await start_oauth(client, org, "instagram")
    assert started.status_code == 200, started.text
    url = started.json()["authorization_url"]
    response = await callback(client, state_of(url), instagram.authorize(url), "instagram")
    assert response.status_code == 200, response.text
    assert result_of(response) == "connected"
    return await connection_of(client, org, "instagram")


async def instagram_connection(rt: Runtime, org: Org) -> Connection | None:
    async with rt.sessionmaker() as session:
        return await session.scalar(
            select(Connection).where(
                Connection.organisation_id == org.id,
                Connection.channel == ConnectionChannel.INSTAGRAM.value,
            )
        )


def instagram_item(campaign: dict[str, Any], variant: str = "announce") -> dict[str, Any]:
    return find_item(campaign, "social", "instagram", variant)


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
    """The campaign's Instagram post of this variant — with `text`, if given — approved and due
    now."""
    item = instagram_item(campaign, variant)
    if text is not None:
        edited = await edit_text(client, org, item["id"], text)
        assert edited.status_code == 200, edited.text
        item = edited.json()
    return await approve_and_publish_now(client, org, item)


def png(
    width: int, height: int, *, colour: tuple[int, int, int, int] = (200, 30, 60, 255)
) -> bytes:
    """A PNG poster of this size."""
    out = io.BytesIO()
    Image.new("RGBA", (width, height), colour).save(out, format="PNG")
    return out.getvalue()


def use_poster(promokit: FakePromoKit, data: bytes) -> None:
    """Make promo-kit generate this poster for the next campaign."""
    promokit.poster_png = lambda generation=None: data
