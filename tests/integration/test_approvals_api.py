"""Approving items (FR-3; architecture §5)."""

from typing import Any

import httpx
from sqlalchemy import select
from tests.conftest import SignedPost
from tests.fakes.clock import FakeClock
from tests.helpers import (
    Org,
    approve,
    approve_as_accepted_proposal,
    find_item,
    force_published,
    get_item,
)

from promotor.channels.base import ConstraintViolation
from promotor.db.models import Approval
from promotor.runtime import Runtime
from promotor.schemas.enums import ChannelName


async def _approve(
    client: httpx.AsyncClient,
    org: Org,
    item: dict[str, Any],
    content_hash: str | None = None,
    facts_version: int | None = None,
) -> httpx.Response:
    return await client.post(
        f"/v1/items/{item['id']}/approve",
        json={
            "content_hash": content_hash or item["content_hash"],
            "facts_version": item["facts_version"] if facts_version is None else facts_version,
        },
        headers=org.headers,
    )


async def test_approval_records_the_approver_the_time_and_the_hash(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], clock: FakeClock, rt: Runtime
) -> None:
    item = find_item(campaign, "email")
    clock.advance(3600)
    approved = (await _approve(client, org, item)).json()
    assert approved["status"] == "approved"
    assert approved["approval"] == {
        "id": approved["approval"]["id"],
        "version_id": item["current_version_id"],
        "content_hash": item["content_hash"],
        "approved_by": "staff-42",
        "approved_at": "2026-10-02T10:00:00Z",
        "voided_at": None,
        "void_reason": None,
        "valid": True,
    }
    async with rt.sessionmaker() as session:
        [row] = (await session.scalars(select(Approval))).all()
    assert row.content_hash == item["content_hash"]


async def test_each_item_is_approved_individually(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    await approve(client, org, find_item(campaign, "landing"))
    after = (await client.get(f"/v1/campaigns/{campaign['id']}", headers=org.headers)).json()
    statuses = {i["kind"]: i["status"] for i in after["items"] if i["kind"] != "social"}
    # The landing page's slot is "on approval", so approving it schedules it (architecture §6).
    assert statuses == {"poster": "draft", "landing": "scheduled", "email": "draft"}


async def test_approving_with_a_stale_hash_is_a_409(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    item = find_item(campaign, "social", "x", "announce")
    edited = (
        await client.put(
            f"/v1/items/{item['id']}/content",
            json={"content": {"text": "Changed after you looked"}},
            headers=org.headers,
        )
    ).json()
    # The approver saw version 1; the item now holds version 2.
    response = await _approve(client, org, item)
    assert response.status_code == 409
    assert response.json() == {
        "error": "hash_mismatch",
        "details": {
            "current_content_hash": edited["content_hash"],
            "given_content_hash": item["content_hash"],
        },
    }
    assert (await get_item(client, org, item["id"]))["status"] == "draft"


async def test_approval_needs_an_approver(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    item = find_item(campaign, "email")
    response = await client.post(
        f"/v1/items/{item['id']}/approve",
        json={"content_hash": item["content_hash"], "facts_version": item["facts_version"]},
        headers={"Authorization": f"Bearer {org.api_key}"},
    )
    assert response.status_code == 400
    assert response.json()["error"] == "missing_actor"


async def test_approving_against_facts_that_have_since_changed_is_a_409(
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    # The approver's screen shows the item as it was before the price changed. The content is
    # unchanged, so its hash still matches — only the facts version gives the staleness away.
    seen = find_item(campaign, "email")
    await signed_post(
        "/v1/events/evt-1001/changes",
        {"delivery_id": "d-1", "type": "updated", "event": {**event, "price": "€15"}},
    )
    stale = await _approve(client, org, seen)
    assert stale.status_code == 409
    assert stale.json() == {
        "error": "facts_changed",
        "details": {"current_facts_version": 2, "given_facts_version": 1},
    }
    current = await get_item(client, org, seen["id"])
    assert (current["status"], current["approval"]) == ("needs_reapproval", None)
    assert current["content_hash"] == seen["content_hash"]

    # Having seen the item again, with the new facts, the approval goes through.
    assert current["facts_version"] == 2
    assert (await _approve(client, org, current)).json()["status"] == "approved"


async def test_an_approval_must_name_the_facts_version(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    item = find_item(campaign, "email")
    missing = await client.post(
        f"/v1/items/{item['id']}/approve",
        json={"content_hash": item["content_hash"]},
        headers=org.headers,
    )
    assert missing.status_code == 400
    assert missing.json()["details"][0]["loc"] == ["body", "facts_version"]
    # A version the event has not reached yet is no better than an old one.
    ahead = await _approve(client, org, item, facts_version=2)
    assert (ahead.status_code, ahead.json()["error"]) == (409, "facts_changed")
    assert (await get_item(client, org, item["id"]))["status"] == "draft"


async def test_nothing_is_approved_directly_once_the_event_has_sold_out(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    await signed_post("/v1/events/evt-1001/changes", {"delivery_id": "d-1", "type": "sold_out"})
    draft = find_item(campaign, "social", "x", "lastcall")
    response = await _approve(client, org, draft)
    assert response.status_code == 409
    assert response.json() == {
        "error": "event_sold_out",
        "details": {"host_event_ref": "evt-1001"},
    }
    after = await get_item(client, org, draft["id"])
    assert (after["status"], after["approval"]) == ("draft", None)

    # The one way in is an accepted proposal: the sold-out replacement (FR-19).
    await approve_as_accepted_proposal(rt, draft)
    replacement = await get_item(client, org, draft["id"])
    # Approved, and so scheduled for its default slot.
    assert replacement["status"] == "scheduled"
    assert replacement["approval"]["valid"] is True


async def test_an_item_edited_after_the_sell_out_cannot_be_reapproved_directly(
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    approved = await approve(client, org, find_item(campaign, "email"))
    await signed_post("/v1/events/evt-1001/changes", {"delivery_id": "d-1", "type": "sold_out"})
    edited = (
        await client.put(
            f"/v1/items/{approved['id']}/content",
            json={"content": {"subject": "Last few!", "body_html": "<p>{{unsubscribe}}</p>"}},
            headers=org.headers,
        )
    ).json()
    assert edited["status"] == "draft"
    response = await _approve(client, org, edited)
    assert (response.status_code, response.json()["error"]) == (409, "event_sold_out")


async def test_malformed_hash_is_a_400(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    response = await _approve(client, org, find_item(campaign, "email"), "not-a-hash")
    assert response.status_code == 400


async def test_the_poster_and_contentless_items_cannot_be_approved(
    client: httpx.AsyncClient, org: Org, event: dict[str, Any], promokit: Any
) -> None:
    promokit.asset_errors = {"email": "LLM timed out"}
    campaign = (
        await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    ).json()
    poster = await _approve(client, org, find_item(campaign, "poster"))
    assert (poster.status_code, poster.json()["error"]) == (409, "not_approvable")
    email = await _approve(client, org, find_item(campaign, "email"), "0" * 64)
    assert (email.status_code, email.json()["error"]) == (409, "no_content")


async def test_an_item_cannot_be_approved_twice_or_after_publishing(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], rt: Runtime
) -> None:
    item = await approve(client, org, find_item(campaign, "email"))
    again = await _approve(client, org, item)
    assert (again.status_code, again.json()["error"]) == (409, "not_approvable")
    await force_published(rt, item["id"])
    published = await _approve(client, org, item)
    assert published.status_code == 409


async def test_a_channel_constraint_violation_blocks_approval(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], rt: Runtime
) -> None:
    class TooLong:
        channel = ChannelName.X

        async def validate(self, content: Any) -> list[ConstraintViolation]:
            return [ConstraintViolation("too_long", "over 280 weighted characters", "text")]

    rt.adapters[ChannelName.X] = TooLong()  # type: ignore[assignment]
    item = find_item(campaign, "social", "x", "announce")
    response = await _approve(client, org, item)
    assert response.status_code == 409
    assert response.json() == {
        "error": "constraint_violation",
        "details": [
            {"code": "too_long", "message": "over 280 weighted characters", "field": "text"}
        ],
    }
    assert (await get_item(client, org, item["id"]))["status"] == "draft"


async def test_a_channel_that_is_not_built_yet_does_not_block_approval(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    # Every real adapter is a stub in this phase: `validate` raises NotImplementedError.
    for item in campaign["items"]:
        if item["kind"] != "poster":
            assert (await _approve(client, org, item)).status_code == 200


async def test_approval_calls_the_schedulers_on_approved_hook(
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    monkeypatch: Any,
) -> None:
    from promotor.scheduler import service as scheduler

    seen: list[str] = []

    async def on_approved(rt: Any, session: Any, item_id: Any, publish_now: bool = False) -> None:
        seen.append(str(item_id))

    monkeypatch.setattr(scheduler, "on_approved", on_approved)
    item = await approve(client, org, find_item(campaign, "landing"))
    assert seen == [item["id"]]
