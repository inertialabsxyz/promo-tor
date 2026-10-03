"""The landing page channel: upload the poster, render the HTML, upload the page.

Architecture §11. Owner: Phase A.3.

Publishing a page is a `put` of the same bytes to the same key, so it can be repeated without
harm. `reconcile` still answers the pipeline's question — is the page already there? — by reading
the object back and comparing it with what the approved content renders to (EV-6).
"""

import uuid

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from promotor import hashing
from promotor.channels.base import (
    Checkpoint,
    ConstraintViolation,
    ItemContent,
    MetricSample,
    PermanentError,
    PublishedRef,
    PublishRequest,
    PublishResult,
    TransientError,
)
from promotor.db.models import HostedAsset
from promotor.db.session import session_scope
from promotor.hosting import expiry, landing, poster
from promotor.hosting.store import AssetStoreError, AssetStoreNotConfigured
from promotor.runtime import Runtime
from promotor.schemas.content import LandingContent
from promotor.schemas.enums import ChannelName, FailureCode, HostedAssetKind

_MAX_LISTED = 10


class LandingAdapter:
    channel = ChannelName.LANDING

    def __init__(self, rt: Runtime) -> None:
        self.rt = rt

    async def validate(self, content: ItemContent) -> list[ConstraintViolation]:
        try:
            page = LandingContent.model_validate(dict(content))
        except ValidationError as exc:
            fields = sorted(
                {".".join(str(part) for part in error["loc"]) for error in exc.errors()}
            )
            return [
                ConstraintViolation(
                    "invalid_content", f"not landing page content: {', '.join(fields)}"
                )
            ]
        violations: list[ConstraintViolation] = []
        if page.template_version not in landing.TEMPLATES:
            violations.append(
                ConstraintViolation(
                    "unknown_template_version",
                    f"there is no landing template version {page.template_version!r}",
                    "template_version",
                )
            )
        removed = landing.removed_by_sanitiser(page.body_html)
        if removed:
            listed = ", ".join(removed[:_MAX_LISTED]) + (" …" if len(removed) > _MAX_LISTED else "")
            violations.append(
                ConstraintViolation(
                    "unsafe_html",
                    f"the body has markup a published page cannot contain: {listed}",
                    "body_html",
                )
            )
        if not page.json_ld:
            violations.append(
                ConstraintViolation("json_ld_missing", "the page has no Event JSON-LD", "json_ld")
            )
        elif not landing.is_event_json_ld(page.json_ld):
            violations.append(
                ConstraintViolation(
                    "json_ld_not_event", 'the JSON-LD "@type" is not "Event"', "json_ld"
                )
            )
        return violations

    async def publish(self, request: PublishRequest, checkpoint: Checkpoint) -> PublishResult:
        store = self.rt.asset_store
        # The key holds the event's title: every attempt uses the one the first attempt chose.
        key = _key(request, checkpoint)
        poster_sha256 = request.content.get("poster_sha256")
        try:
            await checkpoint.save(key=key)
            # The page is recorded before it is uploaded, and in its own transaction: from the
            # moment an object may be public there is a row that says so, whatever happens to
            # this process next. `expire_due` works from those rows.
            async with session_scope(self.rt.sessionmaker) as session:
                poster_url = (
                    await poster.ensure_public_png(self.rt, session, poster_sha256)
                    if poster_sha256
                    else None
                )
                data = _render(request, poster_url)
                url = await self._record(session, request, key, data)
            await store.put(key, data, landing.HTML_CONTENT_TYPE)
            return PublishResult(ref=key, url=url)
        except AssetStoreNotConfigured as exc:
            raise PermanentError(FailureCode.CHANNEL_ERROR, str(exc)) from exc
        except AssetStoreError as exc:
            raise TransientError(str(exc)) from exc
        except (poster.PosterNotFound, ValueError) as exc:
            raise PermanentError(FailureCode.CHANNEL_ERROR, str(exc)) from exc

    async def reconcile(
        self, request: PublishRequest, checkpoint: Checkpoint
    ) -> PublishResult | None:
        # Reads the store and writes nothing: recovery calls this while it holds the item's
        # row lock, which a new row that refers to the item would wait on.
        store = self.rt.asset_store
        key = _key(request, checkpoint)
        poster_sha256 = request.content.get("poster_sha256")
        try:
            hosted = await store.get(key)
            if hosted is None:
                return None
            poster_url = store.public_url(poster.png_key(poster_sha256)) if poster_sha256 else None
            if hosted != _render(request, poster_url):
                return None
            return PublishResult(ref=key, url=store.public_url(key))
        except AssetStoreNotConfigured as exc:
            raise PermanentError(FailureCode.CHANNEL_ERROR, str(exc)) from exc
        except AssetStoreError as exc:
            # The question could not be asked: nothing is known, so nothing is sent.
            raise TransientError(str(exc)) from exc
        except ValueError as exc:
            raise PermanentError(FailureCode.CHANNEL_ERROR, str(exc)) from exc

    async def fetch_metrics(self, published: PublishedRef) -> MetricSample | None:
        # A static page on an object store has no metrics of its own.
        return None

    async def _record(
        self, session: AsyncSession, request: PublishRequest, key: str, data: bytes
    ) -> str:
        """Record the page in `hosted_assets` — one row, however often it is uploaded — and
        return its public URL."""
        url = self.rt.asset_store.public_url(key)
        page = await session.scalar(
            select(HostedAsset).where(
                HostedAsset.item_id == request.item_id,
                HostedAsset.kind == HostedAssetKind.LANDING.value,
                HostedAsset.key == key,
                HostedAsset.removed_at.is_(None),
            )
        )
        if page is None:
            page = HostedAsset(
                id=uuid.uuid4(),
                campaign_id=request.campaign_id,
                item_id=request.item_id,
                kind=HostedAssetKind.LANDING.value,
                key=key,
                public_url=url,
                created_at=self.rt.clock.now(),
            )
            session.add(page)
        page.sha256 = hashing.sha256_hex(data)
        page.expires_at = expiry.expiry_time(self.rt.settings, request.event)
        await session.flush()
        return url


def _key(request: PublishRequest, checkpoint: Checkpoint) -> str:
    saved = checkpoint.data.get("key")
    return str(saved) if saved else landing.landing_key(request.event, str(request.campaign_id))


def _render(request: PublishRequest, poster_url: str | None) -> bytes:
    return landing.render_landing(request.content, poster_url=poster_url).encode("utf-8")
