"""EV-2 — Approved bytes only.

The content sent to a channel hashes to the approved hash (D2). The check is on the content the
pipeline hands to the adapter (architecture §5): the fake channel keeps a copy of exactly that.
"""

import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update
from tests.fakes.clock import FakeClock
from tests.helpers import Org, approve, find_item, get_item
from tests.scheduling import fake_channel, fake_only, set_slot, tick

from promotor.config import Settings
from promotor.db.models import Approval, ContentVersion
from promotor.db.session import session_scope
from promotor.hashing import content_hash
from promotor.runtime import Runtime


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return fake_only(settings)


async def _approved_hashes(rt: Runtime) -> dict[str, str]:
    """The hash each item's standing approval is bound to, straight from the database."""
    async with rt.sessionmaker() as session:
        rows = await session.scalars(select(Approval).where(Approval.voided_at.is_(None)))
        return {str(approval.item_id): approval.content_hash for approval in rows}


async def test_every_kind_of_item_is_sent_with_exactly_the_approved_content(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    slot = clock.now() + timedelta(hours=1)
    approved: dict[str, dict[str, Any]] = {}
    for item in campaign["items"]:
        if item["kind"] == "poster":
            continue
        await set_slot(client, org, item["id"], slot)
        approved[item["id"]] = await approve(client, org, item)
    hashes = await _approved_hashes(rt)
    clock.advance(timedelta(hours=1))
    await tick(rt)

    calls = fake_channel(rt).calls
    # Landing, email, and three variants on each of two platforms.
    assert len(calls) == 8
    for call in calls:
        item_id = str(call.request.item_id)
        assert content_hash(call.content) == hashes[item_id]
        assert call.content == approved[item_id]["content"]
        assert call.request.content_hash == hashes[item_id]
    assert {post.idempotency_key for post in fake_channel(rt).posts} == {
        call.idempotency_key for call in calls
    }


async def test_after_an_edit_only_the_reapproved_content_is_sent(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    first = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    await set_slot(client, org, first["id"], clock.now() + timedelta(hours=1))
    edited = await client.put(
        f"/v1/items/{first['id']}/content",
        json={"content": {"text": "Doors now open at seven — see you there"}},
        headers=org.headers,
    )
    second = await approve(client, org, edited.json())
    assert second["content_hash"] != first["content_hash"]
    clock.advance(timedelta(hours=1))
    await tick(rt)

    [call] = fake_channel(rt).calls
    assert call.content == {"text": "Doors now open at seven — see you there"}
    assert content_hash(call.content) == second["approval"]["content_hash"]
    assert content_hash(call.content) != first["approval"]["content_hash"]


async def test_content_that_no_longer_hashes_to_the_approved_hash_is_not_sent(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    email = await approve(client, org, find_item(campaign, "email"))
    await set_slot(client, org, email["id"], clock.now() + timedelta(hours=1))
    # The stored content is altered behind the service's back; its stored hash, and so the
    # approval, still look right. Only recomputing the hash catches it (§10.2 step 4).
    async with session_scope(rt.sessionmaker) as session:
        await session.execute(
            update(ContentVersion)
            .where(ContentVersion.id == uuid.UUID(email["current_version_id"]))
            .values(content={**email["content"], "subject": "Half price tonight only"})
        )
    assert (await get_item(client, org, email["id"]))["approval"]["valid"] is True

    clock.advance(timedelta(hours=1))
    await tick(rt)
    assert fake_channel(rt).calls == []
    item = await get_item(client, org, email["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "approval_invalid")
    assert item["failure_detail"] == "the content does not hash to the approved hash"


async def test_a_retry_sends_the_same_approved_bytes(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    fake = fake_channel(rt)
    fake.fail_transient(times=2)
    landing = await approve(client, org, find_item(campaign, "landing"))
    for _ in range(3):
        await tick(rt)
        clock.advance(30)
    assert (await get_item(client, org, landing["id"]))["status"] == "published"
    assert len(fake.calls) == 3
    for call in fake.calls:
        assert content_hash(call.content) == landing["approval"]["content_hash"]
        assert call.content == landing["content"]
    [post] = fake.posts
    assert content_hash(post.content) == landing["approval"]["content_hash"]


async def test_the_poster_an_item_shows_is_covered_by_the_approved_hash(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    instagram = await approve(client, org, find_item(campaign, "social", "instagram", "announce"))
    # A new poster makes a new version of the item, which voids the approval: the post that
    # was approved with the old image is not sent with the new one.
    response = await client.post(
        f"/v1/campaigns/{campaign['id']}/assets/poster/regenerate", headers=org.headers
    )
    assert response.status_code == 200
    await tick(rt)
    assert fake_channel(rt).calls == []

    current = await get_item(client, org, instagram["id"])
    assert current["content"]["poster_sha256"] != instagram["content"]["poster_sha256"]
    await approve(client, org, current)
    await tick(rt)
    [call] = fake_channel(rt).calls
    assert call.content["poster_sha256"] == current["content"]["poster_sha256"]
    assert content_hash(call.content) == current["content_hash"]
