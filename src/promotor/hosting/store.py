"""The public asset store (architecture §12; D6). Owner: Phase A.3."""

from typing import Protocol

from promotor.config import Settings


class AssetStore(Protocol):
    """Where posters and landing pages are published. Production: Cloudflare R2 over the S3 API."""

    async def put(self, key: str, data: bytes, content_type: str) -> None: ...

    async def delete(self, key: str) -> None: ...

    async def exists(self, key: str) -> bool: ...

    def public_url(self, key: str) -> str: ...


class R2AssetStore:
    """`AssetStore` over the S3 API."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    # Phase A.3 stub — owner implements
    async def put(self, key: str, data: bytes, content_type: str) -> None:
        raise NotImplementedError("Phase A.3")

    # Phase A.3 stub — owner implements
    async def delete(self, key: str) -> None:
        raise NotImplementedError("Phase A.3")

    # Phase A.3 stub — owner implements
    async def exists(self, key: str) -> bool:
        raise NotImplementedError("Phase A.3")

    # Phase A.3 stub — owner implements
    def public_url(self, key: str) -> str:
        raise NotImplementedError("Phase A.3")


# Phase A.3 stub — owner implements
def build_asset_store(settings: Settings) -> AssetStore:
    """The asset store configured in `settings`. Called once per runtime (`runtime.py`)."""
    raise NotImplementedError("Phase A.3")
