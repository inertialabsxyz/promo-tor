"""Poster hosting (architecture §12; FR-9). Owner: Phase A.3."""

from sqlalchemy.ext.asyncio import AsyncSession

from promotor.runtime import Runtime


# Phase A.3 stub — owner implements
async def ensure_public_png(rt: Runtime, session: AsyncSession, sha256: str) -> str:
    """Upload the poster as-is if it is not already public; return its URL."""
    raise NotImplementedError("Phase A.3")


# Phase A.3 stub — owner implements
async def ensure_public_jpeg(rt: Runtime, session: AsyncSession, sha256: str) -> str:
    """Produce the JPEG derivative at a fixed quality if needed; return its URL (Instagram)."""
    raise NotImplementedError("Phase A.3")
