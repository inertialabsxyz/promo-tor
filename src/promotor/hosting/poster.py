"""Poster hosting (architecture §12; FR-9). Owner: Phase A.3.

A poster is published under the hash of its stored bytes — `posters/<sha256>.png`, and
`posters/<sha256>.jpg` for the JPEG derivative — so a key always serves the same image and an
upload that already happened is never repeated.
"""

import asyncio
import io
import uuid

from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from promotor import hashing
from promotor.db.models import Blob, CampaignItem, ContentVersion, HostedAsset
from promotor.runtime import Runtime
from promotor.schemas.enums import HostedAssetKind, ItemKind

# Fixed, so the derivative of a poster is the same bytes every time it is produced (FR-9).
JPEG_QUALITY = 90
JPEG_CONTENT_TYPE = "image/jpeg"
# A JPEG has no transparency: transparent areas of the poster are shown on this colour.
_JPEG_BACKGROUND = (255, 255, 255)


class PosterNotFound(LookupError):
    """No stored poster has this hash."""


def png_key(sha256: str) -> str:
    return f"posters/{sha256}.png"


def jpeg_key(sha256: str) -> str:
    return f"posters/{sha256}.jpg"


def to_jpeg(data: bytes) -> bytes:
    """The image as a baseline RGB JPEG at `JPEG_QUALITY`, flattened onto white."""
    with Image.open(io.BytesIO(data)) as image:
        rgba = image.convert("RGBA")
    flat = Image.new("RGB", rgba.size, _JPEG_BACKGROUND)
    flat.paste(rgba, mask=rgba.getchannel("A"))
    out = io.BytesIO()
    flat.save(out, format="JPEG", quality=JPEG_QUALITY, optimize=False, progressive=False)
    return out.getvalue()


async def ensure_public_png(rt: Runtime, session: AsyncSession, sha256: str) -> str:
    """Upload the poster as-is if it is not already public; return its URL.

    "As-is" is literal: the stored bytes go up under the `.png` key with their own content type,
    which is `image/jpeg` in the rare case promo-kit was configured to return one."""
    key = png_key(sha256)
    if not await rt.asset_store.exists(key):
        blob = await _blob(session, sha256)
        await rt.asset_store.put(key, blob.data, blob.content_type)
    return await _record(rt, session, sha256, HostedAssetKind.POSTER_PNG, key, sha256)


async def ensure_public_jpeg(rt: Runtime, session: AsyncSession, sha256: str) -> str:
    """Produce the JPEG derivative at a fixed quality if needed; return its URL (Instagram)."""
    key = jpeg_key(sha256)
    recorded = await session.scalar(
        select(HostedAsset.sha256)
        .where(HostedAsset.kind == HostedAssetKind.POSTER_JPEG.value, HostedAsset.key == key)
        .limit(1)
    )
    if recorded is None or not await rt.asset_store.exists(key):
        blob = await _blob(session, sha256)
        jpeg = await asyncio.to_thread(to_jpeg, blob.data)
        await rt.asset_store.put(key, jpeg, JPEG_CONTENT_TYPE)
        recorded = hashing.sha256_hex(jpeg)
    return await _record(rt, session, sha256, HostedAssetKind.POSTER_JPEG, key, recorded)


async def _blob(session: AsyncSession, sha256: str) -> Blob:
    blob = await session.scalar(select(Blob).where(Blob.sha256 == sha256))
    if blob is None:
        raise PosterNotFound(f"no stored poster has the hash {sha256}")
    return blob


async def _record(
    rt: Runtime,
    session: AsyncSession,
    poster_sha256: str,
    kind: HostedAssetKind,
    key: str,
    object_sha256: str,
) -> str:
    """Record the hosted object in `hosted_assets`, once for each campaign whose poster it is,
    and return its public URL. `blobs` is shared storage keyed by hash, so two campaigns can
    have the same poster."""
    url = rt.asset_store.public_url(key)
    owners = (
        await session.execute(
            select(CampaignItem.campaign_id, CampaignItem.id)
            .join(ContentVersion, ContentVersion.item_id == CampaignItem.id)
            .where(
                CampaignItem.kind == ItemKind.POSTER.value,
                ContentVersion.content["sha256"].astext == poster_sha256,
            )
            .distinct()
        )
    ).all()
    recorded = set(
        await session.scalars(
            select(HostedAsset.campaign_id).where(
                HostedAsset.kind == kind.value, HostedAsset.key == key
            )
        )
    )
    for campaign_id, item_id in owners:
        if campaign_id in recorded:
            continue
        session.add(
            HostedAsset(
                id=uuid.uuid4(),
                campaign_id=campaign_id,
                item_id=item_id,
                kind=kind.value,
                key=key,
                public_url=url,
                sha256=object_sha256,
                created_at=rt.clock.now(),
            )
        )
    await session.flush()
    return url
