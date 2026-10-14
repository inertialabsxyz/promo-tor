"""Helpers shared by the integration and invariant tests."""

import uuid
from dataclasses import dataclass
from typing import Any

import httpx

from promotor import admin
from promotor.db.models import Organisation
from promotor.db.session import session_scope
from promotor.runtime import Runtime
from tests.fakes import host as fake_host


@dataclass
class Org:
    id: uuid.UUID
    api_key: str
    inbound_secret: str
    host_secret: str

    @property
    def headers(self) -> dict[str, str]:
        """An authenticated call made on behalf of a member of staff."""
        return {"Authorization": f"Bearer {self.api_key}", "X-Actor": "staff-42"}


async def make_org(rt: Runtime, name: str = "Test centre") -> Org:
    async with session_scope(rt.sessionmaker) as session:
        organisation, api_key, secrets = await admin.create_organisation(
            rt, session, name=name, host_webhook_url=fake_host.WEBHOOK_URL
        )
    return Org(
        id=organisation.id,
        api_key=api_key,
        inbound_secret=secrets["inbound_webhook_secret"],
        host_secret=secrets["host_webhook_secret"],
    )


async def set_locale(rt: Runtime, org: Org, locale: str) -> None:
    """Set the language of the organisation's public pages, as `admin set-locale` does."""
    async with session_scope(rt.sessionmaker) as session:
        (await session.get_one(Organisation, org.id)).locale = locale


def find_item(
    campaign: dict[str, Any], kind: str, platform: str | None = None, variant: str | None = None
) -> dict[str, Any]:
    for item in campaign["items"]:
        if item["kind"] == kind and item["platform"] == platform and item["variant"] == variant:
            found: dict[str, Any] = item
            return found
    raise AssertionError(f"no {kind}/{platform}/{variant} item in the campaign")


async def approve(client: httpx.AsyncClient, org: Org, item: dict[str, Any]) -> dict[str, Any]:
    """Approve an item's current content through the API and return the item."""
    response = await client.post(
        f"/v1/items/{item['id']}/approve",
        json={"content_hash": item["content_hash"], "facts_version": item["facts_version"]},
        headers=org.headers,
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def approve_as_accepted_proposal(rt: Runtime, item: dict[str, Any]) -> None:
    """Approve the way proposal acceptance will (Phase A.7): the one path that may approve on a
    sold-out event."""
    from promotor.approvals import service as approvals
    from promotor.auth import Actor
    from promotor.db.models import CampaignItem
    from promotor.schemas.enums import ActorType

    async with session_scope(rt.sessionmaker) as session:
        row = await session.get_one(CampaignItem, uuid.UUID(item["id"]))
        await approvals.approve(
            rt,
            session,
            row,
            content_hash=item["content_hash"],
            facts_version=item["facts_version"],
            actor=Actor(ActorType.STAFF, "staff-42"),
            allow_sold_out=True,
        )


async def get_item(client: httpx.AsyncClient, org: Org, item_id: str) -> dict[str, Any]:
    response = await client.get(f"/v1/items/{item_id}", headers=org.headers)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def force_published(rt: Runtime, item_id: str) -> None:
    """Walk an approved item to `published` the way the pipeline will (Phase A.2), without a
    channel: this phase has no publisher."""
    from promotor.campaigns import lifecycle
    from promotor.db.models import CampaignItem
    from promotor.schemas.enums import ItemStatus

    now = rt.clock.now()
    async with session_scope(rt.sessionmaker) as session:
        item = await session.get_one(CampaignItem, uuid.UUID(item_id))
        if lifecycle.status_of(item) == ItemStatus.APPROVED:
            item.scheduled_at = now
            lifecycle.mark_scheduled(item)
        lifecycle.mark_publishing(item)
        lifecycle.mark_published(item, ref="post-1", url="https://x.test/post-1", now=now)


async def force_scheduled(rt: Runtime, item_id: str) -> None:
    """Make sure an approved item is `scheduled`: one the scheduler left `approved` because it
    has no slot (the email) is given one."""
    from promotor.campaigns import lifecycle
    from promotor.db.models import CampaignItem
    from promotor.schemas.enums import ItemStatus

    async with session_scope(rt.sessionmaker) as session:
        item = await session.get_one(CampaignItem, uuid.UUID(item_id))
        if lifecycle.status_of(item) == ItemStatus.SCHEDULED:
            return
        item.scheduled_at = rt.clock.now()
        lifecycle.mark_scheduled(item)
