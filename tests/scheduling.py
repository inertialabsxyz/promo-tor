"""Helpers for the scheduler and publish-pipeline tests (Phase A.2).

A test module that publishes overrides the `settings` fixture with `fake_only(settings)`, so
every item is routed to the recording fake channel (architecture §11).
"""

import uuid
from datetime import datetime
from typing import Any

import httpx

from promotor.channels import registry
from promotor.channels.fake import FakeChannelAdapter
from promotor.config import Settings
from promotor.db.models import CampaignItem, PublishAttempt
from promotor.observability import REGISTRY
from promotor.publisher import pipeline
from promotor.runtime import Runtime
from promotor.schemas.enums import ChannelName
from tests.helpers import Org, approve, find_item, get_item

__all__ = [
    "adapter_checkpoint",
    "approve",
    "approve_and_publish_now",
    "attempts",
    "audit_actions",
    "fake_channel",
    "fake_only",
    "find_item",
    "get_item",
    "item_row",
    "metric",
    "publish_now",
    "set_slot",
    "tick",
]


def fake_only(settings: Settings) -> Settings:
    return settings.model_copy(update={"enabled_channels": [ChannelName.FAKE]})


def fake_channel(rt: Runtime) -> FakeChannelAdapter:
    adapter = registry.get_adapter(rt, ChannelName.FAKE)
    assert isinstance(adapter, FakeChannelAdapter)
    return adapter


async def tick(rt: Runtime) -> None:
    """One pass of the publish pipeline at the clock's time, as the worker runs it."""
    await pipeline.run_due(rt, rt.clock.now())


async def put_schedule(
    client: httpx.AsyncClient, org: Org, item_id: str, body: dict[str, Any]
) -> httpx.Response:
    return await client.put(f"/v1/items/{item_id}/schedule", json=body, headers=org.headers)


async def set_slot(
    client: httpx.AsyncClient, org: Org, item_id: str, at: datetime | str
) -> dict[str, Any]:
    scheduled_at = at if isinstance(at, str) else at.isoformat()
    response = await put_schedule(client, org, item_id, {"scheduled_at": scheduled_at})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def publish_now(client: httpx.AsyncClient, org: Org, item_id: str) -> dict[str, Any]:
    response = await put_schedule(client, org, item_id, {"publish_now": True})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def approve_and_publish_now(
    client: httpx.AsyncClient, org: Org, item: dict[str, Any]
) -> dict[str, Any]:
    """Approve an item and make it due at the clock's time."""
    approved = await approve(client, org, item)
    if approved["status"] == "scheduled" and approved["slot_source"] == "on_approval":
        return approved
    return await publish_now(client, org, item["id"])


async def post(client: httpx.AsyncClient, org: Org, path: str) -> httpx.Response:
    return await client.post(path, headers=org.headers)


async def item_row(rt: Runtime, item_id: str) -> CampaignItem:
    async with rt.sessionmaker() as session:
        return await session.get_one(CampaignItem, uuid.UUID(item_id))


async def attempts(rt: Runtime, item_id: str) -> list[PublishAttempt]:
    from sqlalchemy import select

    async with rt.sessionmaker() as session:
        rows = await session.scalars(
            select(PublishAttempt)
            .where(PublishAttempt.item_id == uuid.UUID(item_id))
            .order_by(PublishAttempt.attempt_no)
        )
        return list(rows)


def adapter_checkpoint(attempt: PublishAttempt) -> dict[str, Any]:
    """What the adapter saved in the attempt's checkpoint, without the pipeline's own entry."""
    return {key: value for key, value in attempt.checkpoint.items() if key != pipeline.FACTS_KEY}


async def audit_actions(client: httpx.AsyncClient, org: Org, item_id: str) -> list[str]:
    """The actions in the item's audit trail, read through the API. Sorted by name: records
    written at the same instant of the fake clock have no order of their own."""
    response = await client.get("/v1/audit", params={"item_id": item_id}, headers=org.headers)
    assert response.status_code == 200, response.text
    return sorted(entry["action"] for entry in response.json()["entries"])


def metric(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0
