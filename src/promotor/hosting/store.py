"""The public asset store (architecture §12; D6). Owner: Phase A.3."""

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol, TypeVar

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from promotor.config import Settings

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

T = TypeVar("T")

# A poster's key holds the hash of its bytes, so what a key serves never changes. A landing page
# is replaced in place when its event ends or is cancelled, so it is cached only briefly.
_IMMUTABLE_PREFIX = "posters/"
_CACHE_IMMUTABLE = "public, max-age=31536000, immutable"
_CACHE_REPLACEABLE = "public, max-age=300"
_MISSING = ("404", "NoSuchKey", "NotFound")


class AssetStoreError(Exception):
    """The store did not carry out a call. Whatever was asked can be asked again."""


class AssetStoreNotConfigured(AssetStoreError):
    """A hosting setting is missing, so nothing can be published until it is set."""


class AssetStore(Protocol):
    """Where posters and landing pages are published. Production: Cloudflare R2 over the S3 API."""

    async def put(self, key: str, data: bytes, content_type: str) -> None: ...

    async def delete(self, key: str) -> None: ...

    async def exists(self, key: str) -> bool: ...

    async def get(self, key: str) -> bytes | None:
        """The object's bytes, or None if there is no such object."""
        ...

    def public_url(self, key: str) -> str: ...


class R2AssetStore:
    """`AssetStore` over the S3 API."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._client: S3Client | None = None

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        cache = _CACHE_IMMUTABLE if key.startswith(_IMMUTABLE_PREFIX) else _CACHE_REPLACEABLE
        bucket = self._bucket()
        await self._call(
            lambda client: client.put_object(
                Bucket=bucket, Key=key, Body=data, ContentType=content_type, CacheControl=cache
            )
        )

    async def delete(self, key: str) -> None:
        bucket = self._bucket()
        # S3 answers 204 whether or not the object was there.
        await self._call(lambda client: client.delete_object(Bucket=bucket, Key=key))

    async def exists(self, key: str) -> bool:
        bucket = self._bucket()

        def head(client: "S3Client") -> bool:
            try:
                client.head_object(Bucket=bucket, Key=key)
            except ClientError as exc:
                if _is_missing(exc):
                    return False
                raise
            return True

        return await self._call(head)

    async def get(self, key: str) -> bytes | None:
        bucket = self._bucket()

        def read(client: "S3Client") -> bytes | None:
            try:
                return client.get_object(Bucket=bucket, Key=key)["Body"].read()
            except ClientError as exc:
                if _is_missing(exc):
                    return None
                raise

        return await self._call(read)

    def public_url(self, key: str) -> str:
        return f"{self._setting('asset_public_base_url').rstrip('/')}/{key}"

    def _setting(self, name: str) -> str:
        value = getattr(self.settings, name)
        if not value:
            raise AssetStoreNotConfigured(f"PROMOTOR_{name.upper()} is not set")
        return str(value)

    def _bucket(self) -> str:
        return self._setting("asset_store_bucket")

    def _s3(self) -> "S3Client":
        if self._client is None:
            access_key = self.settings.asset_store_access_key
            secret_key = self.settings.asset_store_secret_key
            if access_key is None or secret_key is None:
                raise AssetStoreNotConfigured("the asset store access key or secret key is not set")
            endpoint = self._setting("asset_store_endpoint")
            try:
                self._client = boto3.client(
                    "s3",
                    endpoint_url=endpoint,
                    aws_access_key_id=access_key.get_secret_value(),
                    aws_secret_access_key=secret_key.get_secret_value(),
                    # R2 has one region, named "auto"; other S3-compatible stores ignore it.
                    region_name="auto",
                    config=Config(
                        signature_version="s3v4",
                        s3={"addressing_style": "path"},
                        connect_timeout=5,
                        read_timeout=30,
                        retries={"max_attempts": 2, "mode": "standard"},
                        # botocore's default trailing checksums are an AWS extension that other
                        # S3-compatible stores reject.
                        request_checksum_calculation="when_required",
                        response_checksum_validation="when_required",
                    ),
                )
            except (ValueError, BotoCoreError) as exc:
                # The S3 client refuses an endpoint that is not a URL (one with no scheme, say)
                # before it makes any call. Callers that carry on when the store fails — event
                # cancellation (EV-5) — only know `AssetStoreError`.
                raise AssetStoreNotConfigured(
                    "PROMOTOR_ASSET_STORE_ENDPOINT is not a URL the S3 client accepts"
                ) from exc
        return self._client

    async def _call(self, fn: Callable[["S3Client"], T]) -> T:
        """Run one blocking S3 call off the event loop."""
        client = self._s3()
        try:
            return await asyncio.to_thread(fn, client)
        except ClientError as exc:
            error = exc.response.get("Error", {})
            raise AssetStoreError(
                f"the asset store refused the call: {error.get('Code', 'unknown')}"
            ) from exc
        except BotoCoreError as exc:
            raise AssetStoreError(f"the asset store could not be reached: {exc}") from exc


def _is_missing(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") in _MISSING


def build_asset_store(settings: Settings) -> AssetStore:
    """The asset store configured in `settings`. Called once per runtime (`runtime.py`).

    Nothing is checked or connected here: a missing setting is reported by the first call that
    needs it, so a deployment without hosting still runs its other channels.
    """
    return R2AssetStore(settings)
