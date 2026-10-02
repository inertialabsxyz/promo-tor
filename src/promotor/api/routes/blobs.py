"""Poster images, for review before anything is published (architecture §7)."""

from typing import Annotated

from fastapi import APIRouter, Path, Response

from promotor.api.deps import PrincipalDep, SessionDep
from promotor.campaigns import service

router = APIRouter(tags=["blobs"])

Sha256Path = Annotated[str, Path(pattern=r"^[0-9a-f]{64}$")]


@router.get(
    "/blobs/{sha256}",
    response_class=Response,
    responses={200: {"content": {"image/png": {}, "image/jpeg": {}}}},
)
async def get_blob(sha256: Sha256Path, session: SessionDep, principal: PrincipalDep) -> Response:
    """The poster image with this hash — the `sha256` of a poster item's content, or the
    `poster_sha256` of an item that shows it. Only a poster of one of the organisation's own
    campaigns is served."""
    blob = await service.get_poster_blob(session, principal.organisation_id, sha256)
    return Response(
        content=blob.data,
        media_type=blob.content_type,
        headers={
            # The bytes for a hash never change, but they are the organisation's, not public.
            "Cache-Control": "private, max-age=31536000, immutable",
            "ETag": f'"{blob.sha256}"',
            "X-Content-Type-Options": "nosniff",
        },
    )
