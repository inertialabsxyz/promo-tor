"""EV-3 — Edits void approval.

Any content change to an approved item returns it to draft (FR-3, D2). "Any content change" is
an edit, a regeneration, a new poster for an item that shows the poster, or a version added on
behalf of a proposal — every path that creates a content version.
"""

import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from tests.conftest import SignedPost
from tests.helpers import Org, approve, find_item, force_scheduled, get_item

from promotor.approvals import service as approvals
from promotor.campaigns import service as campaigns
from promotor.db.models import Approval, CampaignItem
from promotor.db.session import session_scope
from promotor.runtime import Runtime
from promotor.schemas.enums import VersionSource

EDITS: dict[str, dict[str, Any]] = {
    "landing": {
        "meta_title": "Edited",
        "meta_description": "Edited",
        "body_html": "<p>Edited</p>",
        "json_ld": {"@type": "Event", "name": "Edited"},
    },
    # Keeps promo-kit's unsubscribe placeholder, which the email channel will require (A.4).
    "email": {"subject": "Edited", "body_html": "<p>Edited</p><p>{{unsubscribe}}</p>"},
    "social": {"text": "Edited"},
}
PUBLISHABLE = [
    ("landing", None, None),
    ("email", None, None),
    ("social", "x", "announce"),
    ("social", "instagram", "lastcall"),
]


async def _has_valid_approval(rt: Runtime, item_id: str) -> bool:
    """What the publish pipeline will ask before sending an item (architecture §10.2)."""
    async with rt.sessionmaker() as session:
        item = await session.get_one(CampaignItem, uuid.UUID(item_id))
        return await approvals.valid_approval(session, item) is not None


async def _assert_voided(
    rt: Runtime, client: httpx.AsyncClient, org: Org, item_id: str, approved_hash: str
) -> None:
    item = await get_item(client, org, item_id)
    assert item["status"] == "draft"
    assert item["content_hash"] != approved_hash
    assert item["approval"]["valid"] is False
    assert item["approval"]["voided_at"] is not None
    assert item["approval"]["void_reason"] == "content_changed"
    # The approval still names the content that was approved, not the new content.
    assert item["approval"]["content_hash"] == approved_hash
    assert not await _has_valid_approval(rt, item_id)


@pytest.mark.parametrize(("kind", "platform", "variant"), PUBLISHABLE)
async def test_an_edit_returns_an_approved_item_to_draft(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    kind: str,
    platform: str | None,
    variant: str | None,
) -> None:
    approved = await approve(client, org, find_item(campaign, kind, platform, variant))
    assert await _has_valid_approval(rt, approved["id"])

    response = await client.put(
        f"/v1/items/{approved['id']}/content", json={"content": EDITS[kind]}, headers=org.headers
    )
    assert response.status_code == 200
    await _assert_voided(rt, client, org, approved["id"], approved["content_hash"])


async def test_the_smallest_edit_voids_the_approval(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    approved = await approve(client, org, find_item(campaign, "social", "x", "announce"))
    text = approved["content"]["text"]
    await client.put(
        f"/v1/items/{approved['id']}/content",
        json={"content": {"text": text + " "}},
        headers=org.headers,
    )
    await _assert_voided(rt, client, org, approved["id"], approved["content_hash"])


async def test_an_edit_voids_the_approval_of_a_scheduled_item(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    approved = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    await force_scheduled(rt, approved["id"])
    assert (await get_item(client, org, approved["id"]))["status"] == "scheduled"
    await client.put(
        f"/v1/items/{approved['id']}/content",
        json={"content": EDITS["social"]},
        headers=org.headers,
    )
    await _assert_voided(rt, client, org, approved["id"], approved["content_hash"])


async def test_an_edit_voids_the_approval_of_a_paused_item(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    approved = await approve(client, org, find_item(campaign, "email"))
    await signed_post("/v1/events/evt-1001/changes", {"delivery_id": "d-1", "type": "sold_out"})
    assert (await get_item(client, org, approved["id"]))["status"] == "paused"
    await client.put(
        f"/v1/items/{approved['id']}/content", json={"content": EDITS["email"]}, headers=org.headers
    )
    await _assert_voided(rt, client, org, approved["id"], approved["content_hash"])
    assert (await get_item(client, org, approved["id"]))["paused_from"] is None


@pytest.mark.parametrize("asset", ["social", "email", "landing"])
async def test_a_regeneration_returns_approved_items_to_draft(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], asset: str
) -> None:
    approved = [
        await approve(client, org, item) for item in campaign["items"] if item["kind"] == asset
    ]
    response = await client.post(
        f"/v1/campaigns/{campaign['id']}/assets/{asset}/regenerate", headers=org.headers
    )
    assert response.status_code == 200
    for item in approved:
        await _assert_voided(rt, client, org, item["id"], item["content_hash"])


async def test_a_new_poster_voids_the_approval_of_every_item_that_shows_it(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    approved = {
        item["id"]: await approve(client, org, item)
        for item in campaign["items"]
        if item["kind"] != "poster"
    }
    response = await client.post(
        f"/v1/campaigns/{campaign['id']}/assets/poster/regenerate", headers=org.headers
    )
    assert response.status_code == 200

    for item in response.json()["items"]:
        if item["kind"] == "poster":
            continue
        shows_poster = item["kind"] == "landing" or item["platform"] == "instagram"
        if shows_poster:
            # Its content — and so its hash — now covers a different image.
            await _assert_voided(rt, client, org, item["id"], approved[item["id"]]["content_hash"])
        else:
            # X posts and the email do not show the poster: their approvals stand.
            assert item["status"] in ("approved", "scheduled")
            assert item["approval"]["valid"] is True
            assert await _has_valid_approval(rt, item["id"])


async def test_a_version_added_for_a_proposal_voids_the_approval(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    approved = await approve(client, org, find_item(campaign, "social", "x", "lastcall"))
    async with session_scope(rt.sessionmaker) as session:
        item = await session.get_one(CampaignItem, uuid.UUID(approved["id"]))
        await campaigns.add_version(
            rt,
            session,
            item,
            {"text": "Rewritten"},
            source=VersionSource.PROPOSAL,
            created_by="staff-42",
        )
    await _assert_voided(rt, client, org, approved["id"], approved["content_hash"])


async def test_an_old_approval_never_covers_content_edited_back_to_the_same_text(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    approved = await approve(client, org, find_item(campaign, "social", "x", "announce"))
    original = approved["content"]
    for content in ({"text": "Something else"}, original):
        await client.put(
            f"/v1/items/{approved['id']}/content", json={"content": content}, headers=org.headers
        )
    item = await get_item(client, org, approved["id"])
    # The content hashes to the approved hash again, but the approval was voided and stays so.
    assert item["content_hash"] == approved["content_hash"]
    assert item["status"] == "draft"
    assert item["approval"]["valid"] is False
    assert not await _has_valid_approval(rt, approved["id"])


async def test_saving_unchanged_content_is_not_a_content_change(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    approved = await approve(client, org, find_item(campaign, "email"))
    response = await client.put(
        f"/v1/items/{approved['id']}/content",
        json={"content": approved["content"]},
        headers=org.headers,
    )
    assert response.status_code == 200
    item = response.json()
    assert (item["status"], item["version_no"]) == ("approved", 1)
    assert item["approval"]["valid"] is True


async def test_reapproving_binds_a_new_approval_to_the_new_hash(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    first = await approve(client, org, find_item(campaign, "email"))
    edited = (
        await client.put(
            f"/v1/items/{first['id']}/content",
            json={"content": EDITS["email"]},
            headers=org.headers,
        )
    ).json()
    second = await approve(client, org, edited)
    assert second["status"] == "approved"
    assert second["approval"]["content_hash"] == edited["content_hash"]
    assert second["approval"]["valid"] is True

    async with rt.sessionmaker() as session:
        rows = (
            await session.scalars(select(Approval).order_by(Approval.approved_at, Approval.id))
        ).all()
    assert len(rows) == 2
    assert sum(row.voided_at is None for row in rows) == 1


async def test_an_approval_is_only_valid_for_the_exact_hash(rt: Runtime) -> None:
    from datetime import UTC, datetime

    from promotor.db.models import ContentVersion

    now = datetime(2026, 10, 2, tzinfo=UTC)
    version = ContentVersion(content_hash="a" * 64)
    other = ContentVersion(content_hash="b" * 64)
    approval = Approval(content_hash="a" * 64, approved_by="s", approved_at=now)
    assert approvals.is_valid(approval, version)
    assert not approvals.is_valid(approval, other)
    assert not approvals.is_valid(approval, None)
    assert not approvals.is_valid(None, version)
    approval.voided_at = now
    assert not approvals.is_valid(approval, version)
