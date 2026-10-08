"""The two campaign operations proposal acceptance (A.7) will call (architecture §14.4)."""

import uuid
from typing import Any

import httpx
import pytest
from tests.conftest import SignedPost
from tests.helpers import Org, approve, find_item, get_item

from promotor import hashing
from promotor.api.errors import Conflict
from promotor.campaigns import service
from promotor.campaigns.service import InvalidContent
from promotor.db.models import Campaign, CampaignItem
from promotor.db.session import session_scope
from promotor.runtime import Runtime
from promotor.schemas.enums import ItemKind, Platform, Variant, VersionSource


async def test_add_item_creates_a_draft_item_with_origin_proposal(
    rt: Runtime, client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    replaced = find_item(campaign, "social", "x", "lastcall")
    async with session_scope(rt.sessionmaker) as session:
        row = await session.get_one(Campaign, uuid.UUID(campaign["id"]))
        item = await service.add_item(
            rt,
            session,
            row,
            kind=ItemKind.SOCIAL,
            platform=Platform.X,
            variant=Variant.EXTRA,
            content={"text": "Sold out — join the waitlist"},
            created_by="staff-42",
            replaces_item_id=uuid.UUID(replaced["id"]),
        )

    added = await get_item(client, org, str(item.id))
    assert added["origin"] == "proposal"
    assert added["variant"] == "extra"
    assert added["status"] == "draft"
    assert added["replaces_item_id"] == replaced["id"]
    assert added["depends_on"] == ["title", "eventDate", "venue", "price", "ticketUrl"]
    assert added["content_hash"] == hashing.content_hash({"text": "Sold out — join the waitlist"})
    versions = (await client.get(f"/v1/items/{item.id}/versions", headers=org.headers)).json()[
        "versions"
    ]
    assert [(v["version_no"], v["source"]) for v in versions] == [(1, "proposal")]
    # It is an ordinary item from here on: it can be approved like any other.
    assert (await approve(client, org, added))["status"] == "approved"


async def test_add_item_validates_content_and_refuses_a_cancelled_campaign(
    rt: Runtime, campaign: dict[str, Any], signed_post: SignedPost
) -> None:
    async with rt.sessionmaker() as session:
        row = await session.get_one(Campaign, uuid.UUID(campaign["id"]))
        with pytest.raises(InvalidContent):
            await service.add_item(
                rt,
                session,
                row,
                kind=ItemKind.SOCIAL,
                platform=Platform.X,
                variant=Variant.EXTRA,
                content={"caption": "wrong shape"},
                created_by=None,
            )
    await signed_post("/v1/events/evt-1001/changes", {"delivery_id": "d-1", "type": "cancelled"})
    async with rt.sessionmaker() as session:
        row = await session.get_one(Campaign, uuid.UUID(campaign["id"]))
        with pytest.raises(Conflict):
            await service.add_item(
                rt,
                session,
                row,
                kind=ItemKind.SOCIAL,
                platform=Platform.X,
                variant=Variant.EXTRA,
                content={"text": "Too late"},
                created_by=None,
            )


async def test_add_version_with_source_proposal_voids_the_approval(
    rt: Runtime, client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    target = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    async with session_scope(rt.sessionmaker) as session:
        item = await session.get_one(CampaignItem, uuid.UUID(target["id"]))
        version = await service.add_version(
            rt,
            session,
            item,
            {"text": "A rewrite from the agent"},
            source=VersionSource.PROPOSAL,
            created_by="staff-42",
        )
    after = await get_item(client, org, target["id"])
    assert after["current_version_id"] == str(version.id)
    assert after["version_no"] == 2
    assert after["status"] == "draft"
    assert after["approval"]["valid"] is False
    assert after["approval"]["void_reason"] == "content_changed"
