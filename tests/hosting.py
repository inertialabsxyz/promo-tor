"""Helpers for the hosting and landing-channel tests (Phase A.3).

A test module that publishes a landing page overrides the `settings` fixture with
`hosting_settings(settings)` and installs the in-memory store with `install_store(rt)`, so the
real landing adapter runs through the real pipeline and nothing reaches an object store.
"""

import uuid
from typing import Any

import httpx
from sqlalchemy import select

from promotor import hashing
from promotor.channels.base import PublishRequest
from promotor.config import Settings
from promotor.db.models import HostedAsset
from promotor.hosting import landing
from promotor.publisher import pipeline
from promotor.runtime import Runtime
from promotor.schemas.enums import ItemKind
from tests.fakes.asset_store import PUBLIC_BASE_URL, FakeAssetStore
from tests.helpers import Org, approve, find_item, get_item

CHANGES = "/v1/events/evt-1001/changes"


def hosting_settings(settings: Settings, **changes: Any) -> Settings:
    return settings.model_copy(update={"asset_public_base_url": PUBLIC_BASE_URL, **changes})


def install_store(rt: Runtime) -> FakeAssetStore:
    store = FakeAssetStore()
    rt.asset_store_override = store
    return store


def page_key(campaign: dict[str, Any]) -> str:
    return landing.landing_key(campaign["event"], campaign["id"])


async def publish_landing(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> dict[str, Any]:
    """Approve the campaign's landing item and run the pipeline: its slot is "on approval"."""
    approved = await approve(client, org, find_item(campaign, "landing"))
    await pipeline.run_due(rt, rt.clock.now())
    return await get_item(client, org, approved["id"])


async def hosted_assets(rt: Runtime, kind: str | None = None) -> list[HostedAsset]:
    async with rt.sessionmaker() as session:
        query = select(HostedAsset).order_by(HostedAsset.created_at, HostedAsset.kind)
        if kind is not None:
            query = query.where(HostedAsset.kind == kind)
        return list(await session.scalars(query))


async def edit(
    client: httpx.AsyncClient, org: Org, item: dict[str, Any], **changes: Any
) -> httpx.Response:
    """Change fields of a landing item's content the way staff do."""
    content = {
        key: item["content"][key]
        for key in ("meta_title", "meta_description", "body_html", "json_ld")
    }
    return await client.put(
        f"/v1/items/{item['id']}/content",
        json={"content": {**content, **changes}},
        headers=org.headers,
    )


def landing_request(
    org: Org,
    campaign: dict[str, Any],
    item: dict[str, Any],
    *,
    content: dict[str, Any] | None = None,
) -> PublishRequest:
    """The request the pipeline builds for a landing item, for calling the adapter directly."""
    content = dict(item["content"] if content is None else content)
    return PublishRequest(
        item_id=uuid.UUID(item["id"]),
        campaign_id=uuid.UUID(campaign["id"]),
        organisation_id=org.id,
        kind=ItemKind.LANDING,
        platform=None,
        variant=None,
        content=content,
        content_hash=hashing.content_hash(content),
        idempotency_key=f"{item['id']}:{item['current_version_id']}",
        host_event_ref=campaign["host_event_ref"],
        event=campaign["event"],
    )
