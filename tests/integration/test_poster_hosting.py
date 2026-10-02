"""Posters in the public asset store, with the in-memory store (architecture §12; FR-9)."""

import io
from typing import Any

import pytest
from PIL import Image
from tests.fakes.asset_store import FakeAssetStore
from tests.helpers import find_item
from tests.hosting import hosted_assets, hosting_settings, install_store

from promotor import hashing
from promotor.config import Settings
from promotor.db.session import session_scope
from promotor.hosting import poster
from promotor.runtime import Runtime


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return hosting_settings(settings)


@pytest.fixture
def store(rt: Runtime) -> FakeAssetStore:
    return install_store(rt)


async def test_ensure_public_jpeg_publishes_the_derivative_once_and_records_it(
    rt: Runtime, campaign: dict[str, Any], store: FakeAssetStore
) -> None:
    sha256 = find_item(campaign, "poster")["content"]["sha256"]
    async with session_scope(rt.sessionmaker) as session:
        url = await poster.ensure_public_jpeg(rt, session, sha256)
    key = f"posters/{sha256}.jpg"
    assert url == f"https://assets.test/{key}"
    stored = store.objects[key]
    assert stored.content_type == "image/jpeg"
    with Image.open(io.BytesIO(stored.data)) as image:
        assert image.format == "JPEG"

    async with session_scope(rt.sessionmaker) as session:
        assert await poster.ensure_public_jpeg(rt, session, sha256) == url
    assert len(store.puts_of(key)) == 1
    [jpeg] = await hosted_assets(rt, "poster_jpeg")
    assert jpeg.sha256 == hashing.sha256_hex(stored.data)
    assert (jpeg.key, jpeg.public_url) == (key, url)
    assert str(jpeg.campaign_id) == campaign["id"]
    assert str(jpeg.item_id) == find_item(campaign, "poster")["id"]
    # The PNG is not published as a side effect.
    assert await hosted_assets(rt, "poster_png") == []


async def test_ensure_public_png_publishes_the_stored_bytes_once(
    rt: Runtime, campaign: dict[str, Any], store: FakeAssetStore, promokit: Any
) -> None:
    sha256 = find_item(campaign, "poster")["content"]["sha256"]
    for _ in range(2):
        async with session_scope(rt.sessionmaker) as session:
            url = await poster.ensure_public_png(rt, session, sha256)
    assert url == f"https://assets.test/posters/{sha256}.png"
    [put] = store.puts
    assert put.data == promokit.poster_png(1)
    assert len(await hosted_assets(rt, "poster_png")) == 1


async def test_a_poster_that_was_never_stored_cannot_be_published(
    rt: Runtime, store: FakeAssetStore
) -> None:
    for ensure in (poster.ensure_public_png, poster.ensure_public_jpeg):
        async with session_scope(rt.sessionmaker) as session:
            with pytest.raises(poster.PosterNotFound):
                await ensure(rt, session, "ab" * 32)
    assert store.puts == []
