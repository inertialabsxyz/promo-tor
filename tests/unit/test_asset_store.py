"""`R2AssetStore` against a fake S3 endpoint on localhost (architecture §12; D6, D10)."""

from collections.abc import Iterator
from typing import Any

import pytest
from tests.fakes.asset_store import FakeAssetStore
from tests.fakes.s3 import FakeS3, fake_s3

from promotor.config import Settings
from promotor.hosting.store import (
    AssetStore,
    AssetStoreError,
    AssetStoreNotConfigured,
    R2AssetStore,
    build_asset_store,
)

ACCESS_KEY = "AKIATESTACCESSKEY0001"  # made up
SECRET_KEY = "test-secret-key-0123456789abcdef"  # made up


def _settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


@pytest.fixture
def s3() -> Iterator[FakeS3]:
    with fake_s3() as s3:
        yield s3


@pytest.fixture
def store(s3: FakeS3) -> AssetStore:
    return build_asset_store(
        _settings(
            asset_store_endpoint=s3.endpoint,
            asset_store_bucket="promo",
            asset_store_access_key=ACCESS_KEY,
            asset_store_secret_key=SECRET_KEY,
            asset_public_base_url="https://assets.example/",
        )
    )


async def test_put_stores_the_bytes_and_the_content_type_in_the_bucket(
    store: AssetStore, s3: FakeS3
) -> None:
    await store.put("events/jazz-1234/index.html", b"<p>hi</p>", "text/html; charset=utf-8")
    assert s3.objects == {
        "/promo/events/jazz-1234/index.html": (b"<p>hi</p>", "text/html; charset=utf-8")
    }
    [request] = s3.requests
    assert request.method == "PUT"
    # Signed with the configured key; the secret itself never goes over the wire.
    assert f"Credential={ACCESS_KEY}/" in request.headers["authorization"]
    assert SECRET_KEY not in str(request.headers)
    # A plain body: no AWS-only chunked trailing checksum, which other stores reject.
    assert "aws-chunked" not in request.headers.get("content-encoding", "")


async def test_a_page_is_cached_briefly_and_a_poster_for_good(
    store: AssetStore, s3: FakeS3
) -> None:
    await store.put("events/jazz-1234/index.html", b"<p>hi</p>", "text/html; charset=utf-8")
    await store.put("posters/abc.png", b"png", "image/png")
    page, poster = s3.requests
    assert page.headers["cache-control"] == "public, max-age=300"
    assert poster.headers["cache-control"] == "public, max-age=31536000, immutable"


async def test_exists_and_get_see_what_was_put(store: AssetStore) -> None:
    assert await store.exists("posters/abc.png") is False
    assert await store.get("posters/abc.png") is None
    await store.put("posters/abc.png", b"\x89PNG bytes", "image/png")
    assert await store.exists("posters/abc.png") is True
    assert await store.get("posters/abc.png") == b"\x89PNG bytes"


async def test_put_replaces_and_delete_removes(store: AssetStore) -> None:
    await store.put("events/a/index.html", b"one", "text/html")
    await store.put("events/a/index.html", b"two", "text/html")
    assert await store.get("events/a/index.html") == b"two"
    await store.delete("events/a/index.html")
    assert await store.exists("events/a/index.html") is False
    # Deleting what is not there is not an error: expiry can be repeated.
    await store.delete("events/a/index.html")


def test_the_public_url_is_the_public_base_url_plus_the_key(store: AssetStore) -> None:
    assert store.public_url("posters/abc.png") == "https://assets.example/posters/abc.png"


async def test_a_refused_call_is_an_asset_store_error_without_the_secret(
    store: AssetStore, s3: FakeS3
) -> None:
    s3.deny = True
    for call in (
        store.put("posters/abc.png", b"png", "image/png"),
        store.exists("posters/abc.png"),
        store.get("posters/abc.png"),
        store.delete("posters/abc.png"),
    ):
        with pytest.raises(AssetStoreError) as raised:
            await call
        assert not isinstance(raised.value, AssetStoreNotConfigured)
        assert SECRET_KEY not in str(raised.value)


async def test_an_unreachable_endpoint_is_an_asset_store_error() -> None:
    store = R2AssetStore(
        _settings(
            # Nothing listens on port 9: the connection is refused at once.
            asset_store_endpoint="http://127.0.0.1:9",
            asset_store_bucket="promo",
            asset_store_access_key=ACCESS_KEY,
            asset_store_secret_key=SECRET_KEY,
            asset_public_base_url="https://assets.example",
        )
    )
    with pytest.raises(AssetStoreError):
        await store.put("posters/abc.png", b"png", "image/png")


@pytest.mark.parametrize(
    "missing",
    [
        "asset_store_endpoint",
        "asset_store_bucket",
        "asset_store_access_key",
        "asset_store_secret_key",
    ],
)
async def test_a_missing_setting_is_reported_by_the_first_call_that_needs_it(missing: str) -> None:
    values = {
        "asset_store_endpoint": "http://127.0.0.1:9",
        "asset_store_bucket": "promo",
        "asset_store_access_key": ACCESS_KEY,
        "asset_store_secret_key": SECRET_KEY,
    }
    del values[missing]
    # Building the store checks nothing, so a deployment without hosting still starts.
    store = build_asset_store(_settings(**values))
    with pytest.raises(AssetStoreNotConfigured):
        await store.put("posters/abc.png", b"png", "image/png")
    with pytest.raises(AssetStoreNotConfigured, match="PROMOTOR_ASSET_PUBLIC_BASE_URL"):
        store.public_url("posters/abc.png")


@pytest.mark.parametrize("endpoint", ["acct.r2.example.com", "https://", "not a url"])
async def test_a_malformed_endpoint_is_reported_as_not_configured(endpoint: str) -> None:
    # A caller that carries on when the store fails — event cancellation (EV-5) — only knows
    # `AssetStoreError`: a setting the S3 client refuses must not escape as anything else.
    store = build_asset_store(
        _settings(
            asset_store_endpoint=endpoint,
            asset_store_bucket="promo",
            asset_store_access_key=ACCESS_KEY,
            asset_store_secret_key=SECRET_KEY,
            asset_public_base_url="https://assets.example",
        )
    )
    for call in (
        store.put("posters/abc.png", b"png", "image/png"),
        store.exists("posters/abc.png"),
        store.get("posters/abc.png"),
        store.delete("posters/abc.png"),
    ):
        with pytest.raises(
            AssetStoreNotConfigured, match="PROMOTOR_ASSET_STORE_ENDPOINT"
        ) as raised:
            await call
        assert SECRET_KEY not in str(raised.value)


async def test_the_in_memory_store_behaves_like_the_real_one() -> None:
    store: AssetStore = FakeAssetStore()
    assert await store.get("a") is None
    await store.put("a", b"1", "text/plain")
    assert await store.exists("a") and await store.get("a") == b"1"
    assert store.public_url("a") == "https://assets.test/a"
    await store.delete("a")
    await store.delete("a")
    assert await store.exists("a") is False
