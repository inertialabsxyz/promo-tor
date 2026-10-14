"""EV-12 — Acceptance is approval.

Accepting a proposal records an approval, by the acting user, bound to the hash of the exact
content accepted (including staff edits); that content then satisfies EV-1 and EV-2 like any
other approved item (FR-18, D2).
"""

import uuid
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from tests.agenting import accept, agent_on, get_proposal, propose, propose_new_post
from tests.fakes.clock import FakeClock
from tests.helpers import Org, approve, find_item, get_item
from tests.scheduling import fake_channel, tick

from promotor import hashing
from promotor.config import Settings
from promotor.db.models import Approval
from promotor.runtime import Runtime
from promotor.schemas.enums import ProposalKind

SLOT_IN = timedelta(hours=6)


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return agent_on(settings)


async def _approvals(rt: Runtime, item_id: str) -> list[Approval]:
    async with rt.sessionmaker() as session:
        rows = await session.scalars(
            select(Approval)
            .where(Approval.item_id == uuid.UUID(item_id))
            .order_by(Approval.approved_at, Approval.voided_at.is_(None))
        )
        return list(rows)


async def _count_approvals(rt: Runtime) -> int:
    async with rt.sessionmaker() as session:
        return len((await session.scalars(select(Approval))).all())


def _as(org: Org, actor: str) -> Org:
    """The same organisation's key, acting for another member of staff."""

    class _Other(Org):
        @property
        def headers(self) -> dict[str, str]:
            return {"Authorization": f"Bearer {self.api_key}", "X-Actor": actor}

    return _Other(org.id, org.api_key, org.inbound_secret, org.host_secret)


# --- A new post ------------------------------------------------------------------------------


async def test_accepting_a_new_post_approves_exactly_the_proposed_hash_for_the_actor(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    slot = clock.now() + SLOT_IN
    proposal = await propose_new_post(rt, campaign, slot, "Half the seats are gone")
    assert proposal["proposed_content_hash"] == hashing.content_hash(
        {"text": "Half the seats are gone"}
    )
    before = await _count_approvals(rt)

    response = await accept(
        client, _as(org, "staff-7"), proposal["id"], content_hash=proposal["proposed_content_hash"]
    )
    assert response.status_code == 200, response.text
    item = await get_item(client, org, response.json()["target_item_id"])

    [approval] = await _approvals(rt, item["id"])
    assert await _count_approvals(rt) == before + 1
    assert approval.approved_by == "staff-7"
    assert approval.approved_at == clock.now()
    assert approval.content_hash == proposal["proposed_content_hash"] == item["content_hash"]
    assert str(approval.version_id) == item["current_version_id"]
    assert approval.voided_at is None
    assert item["status"] == "scheduled"
    assert datetime.fromisoformat(item["scheduled_at"]) == slot
    assert response.json()["decided_by"] == "staff-7"

    # It then publishes like any approved item: the approved bytes, once (EV-1, EV-2).
    clock.set(slot)
    await tick(rt)
    [call] = fake_channel(rt).calls
    assert hashing.content_hash(call.content) == approval.content_hash
    assert call.request.content_hash == approval.content_hash

    audit = await client.get(
        "/v1/audit", params={"action": "proposal.accepted"}, headers=org.headers
    )
    [entry] = audit.json()["entries"]
    assert (entry["actor_type"], entry["actor_ref"], entry["item_id"]) == (
        "staff",
        "staff-7",
        item["id"],
    )
    assert entry["detail"]["content_hash"] == approval.content_hash
    assert entry["detail"]["edited"] is False


async def test_content_edited_by_staff_is_what_is_approved_and_published(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    slot = clock.now() + SLOT_IN
    proposal = await propose_new_post(rt, campaign, slot, "The agent's wording")
    edited = {"text": "The wording staff chose"}
    edited_hash = hashing.content_hash(edited)

    response = await accept(client, org, proposal["id"], content=edited, content_hash=edited_hash)
    assert response.status_code == 200, response.text
    item = await get_item(client, org, response.json()["target_item_id"])
    [approval] = await _approvals(rt, item["id"])
    assert approval.content_hash == edited_hash == item["content_hash"]
    assert approval.content_hash != proposal["proposed_content_hash"]
    assert item["content"] == edited

    clock.set(slot)
    await tick(rt)
    [post] = fake_channel(rt).posts
    assert post.content == edited
    assert "agent" not in post.content["text"]


async def test_a_wrong_hash_is_refused_and_nothing_changes(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    proposal = await propose_new_post(rt, campaign, clock.now() + SLOT_IN, "The agent's wording")
    edited = {"text": "The wording staff chose"}
    attempts = [
        # A hash of something else.
        {"content_hash": "0" * 64},
        # Edited content, with the hash of the content the screen showed before the edit.
        {"content": edited, "content_hash": proposal["proposed_content_hash"]},
        # The proposed content, with the hash of an edit that was not sent.
        {"content_hash": hashing.content_hash(edited)},
    ]
    before = await _count_approvals(rt)
    for body in attempts:
        response = await accept(client, org, proposal["id"], **body)
        assert response.status_code == 409, response.text
        assert response.json()["error"] == "hash_mismatch"
    assert (await get_proposal(client, org, proposal["id"]))["status"] == "open"
    assert await _count_approvals(rt) == before
    after = (await client.get(f"/v1/campaigns/{campaign['id']}", headers=org.headers)).json()
    assert len(after["items"]) == len(campaign["items"])
    clock.advance(SLOT_IN)
    await tick(rt)
    assert fake_channel(rt).calls == []


async def test_content_cannot_be_accepted_without_a_hash_or_without_an_actor(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    proposal = await propose_new_post(rt, campaign, clock.now() + SLOT_IN)
    no_hash = await accept(client, org, proposal["id"])
    assert (no_hash.status_code, no_hash.json()["error"]) == (400, "content_hash_required")
    edit_only = await accept(client, org, proposal["id"], content={"text": "Edited"})
    assert (edit_only.status_code, edit_only.json()["error"]) == (400, "content_hash_required")

    no_actor = await client.post(
        f"/v1/proposals/{proposal['id']}/accept",
        json={"content_hash": proposal["proposed_content_hash"]},
        headers={"Authorization": f"Bearer {org.api_key}"},
    )
    assert (no_actor.status_code, no_actor.json()["error"]) == (400, "missing_actor")
    assert (await get_proposal(client, org, proposal["id"]))["status"] == "open"
    assert await _count_approvals(rt) == 0


async def test_edited_content_of_the_wrong_shape_is_refused(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    proposal = await propose_new_post(rt, campaign, clock.now() + SLOT_IN)
    bad = {"text": "Edited", "to": ["maria.rossi@example.org"]}
    response = await accept(
        client, org, proposal["id"], content=bad, content_hash=hashing.content_hash(bad)
    )
    assert (response.status_code, response.json()["error"]) == (400, "invalid_content")
    assert "maria.rossi" not in response.text
    assert await _count_approvals(rt) == 0


async def test_a_proposal_is_accepted_once(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    proposal = await propose_new_post(rt, campaign, clock.now() + SLOT_IN)
    body = {"content_hash": proposal["proposed_content_hash"]}
    assert (await accept(client, org, proposal["id"], **body)).status_code == 200
    again = await accept(client, org, proposal["id"], **body)
    assert (again.status_code, again.json()["error"]) == (409, "proposal_not_open")
    assert await _count_approvals(rt) == 1
    after = (await client.get(f"/v1/campaigns/{campaign['id']}", headers=org.headers)).json()
    assert len(after["items"]) == len(campaign["items"]) + 1


# --- A rewrite -------------------------------------------------------------------------------


async def test_accepting_a_rewrite_adds_the_version_and_approves_its_hash(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    target = await approve(client, _as(org, "staff-1"), find_item(campaign, "social", "x", "mid"))
    proposal = await propose(
        rt,
        campaign,
        kind=ProposalKind.REWRITE,
        target_item_id=target["id"],
        proposed_content={"text": "A sharper mid-cycle post"},
    )
    response = await accept(
        client, _as(org, "staff-7"), proposal["id"], content_hash=proposal["proposed_content_hash"]
    )
    assert response.status_code == 200, response.text
    item = await get_item(client, org, target["id"])
    assert item["content"] == {"text": "A sharper mid-cycle post"}
    assert (item["version_no"], item["status"]) == (2, "scheduled")
    versions = (await client.get(f"/v1/items/{target['id']}/versions", headers=org.headers)).json()
    assert [version["source"] for version in versions["versions"]] == ["generated", "proposal"]

    old, new = await _approvals(rt, target["id"])
    assert (old.approved_by, old.void_reason) == ("staff-1", "content_changed")
    assert (new.approved_by, new.voided_at) == ("staff-7", None)
    assert new.content_hash == proposal["proposed_content_hash"] == item["content_hash"]

    clock.set(datetime.fromisoformat(item["scheduled_at"]))
    await tick(rt)
    [post] = fake_channel(rt).posts
    assert post.content == {"text": "A sharper mid-cycle post"}


async def test_a_rewrite_of_an_item_whose_slot_passed_approves_nothing(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    # Issue 68: the acceptance is an approval, so it is refused like one (`409 slot_passed`)
    # rather than leave the item approved with nothing to publish it.
    target = find_item(campaign, "social", "x", "mid")
    proposal = await propose(
        rt,
        campaign,
        kind=ProposalKind.REWRITE,
        target_item_id=target["id"],
        proposed_content={"text": "A sharper mid-cycle post"},
    )
    clock.set(datetime.fromisoformat(target["scheduled_at"]) + timedelta(minutes=1))
    approvals_before = await _count_approvals(rt)
    response = await accept(
        client, org, proposal["id"], content_hash=proposal["proposed_content_hash"]
    )
    assert (response.status_code, response.json()["error"]) == (409, "slot_passed")
    assert await _count_approvals(rt) == approvals_before
    item = await get_item(client, org, target["id"])
    assert (item["version_no"], item["status"], item["slot_passed"]) == (1, "draft", True)
    assert (await get_proposal(client, org, proposal["id"]))["status"] == "open"
    await tick(rt)
    assert fake_channel(rt).calls == []


async def test_an_instagram_rewrite_keeps_the_poster_the_hash_covers(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    target = find_item(campaign, "social", "instagram", "mid")
    proposal = await propose(
        rt,
        campaign,
        kind=ProposalKind.REWRITE,
        target_item_id=target["id"],
        # Whatever poster the caller names is ignored: promo-tor sets it.
        proposed_content={"text": "New caption"},
    )
    stored = {"text": "New caption", "poster_sha256": target["content"]["poster_sha256"]}
    assert proposal["proposed_content"] == stored
    edited = {"text": "Caption staff chose"}
    edited_hash = hashing.content_hash({**stored, **edited})
    response = await accept(client, org, proposal["id"], content=edited, content_hash=edited_hash)
    assert response.status_code == 200, response.text
    item = await get_item(client, org, target["id"])
    assert item["content"] == {**stored, **edited}
    [approval] = await _approvals(rt, target["id"])
    assert approval.content_hash == edited_hash


# --- Proposals that carry no content approve nothing -----------------------------------------


async def test_a_reschedule_or_a_pause_records_no_approval(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    approved = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    draft = find_item(campaign, "social", "x", "lastcall")
    slot = clock.now() + SLOT_IN
    moved = await propose(
        rt,
        campaign,
        kind=ProposalKind.RESCHEDULE,
        target_item_id=approved["id"],
        proposed_scheduled_at=slot,
    )
    draft_moved = await propose(
        rt,
        campaign,
        kind=ProposalKind.RESCHEDULE,
        target_item_id=draft["id"],
        proposed_scheduled_at=slot,
    )
    with_hash = await accept(client, org, moved["id"], content_hash=approved["content_hash"])
    assert with_hash.status_code == 400
    for proposal in (moved, draft_moved):
        response = await accept(client, org, proposal["id"])
        assert response.status_code == 200, response.text
    assert await _count_approvals(rt) == 1

    item = await get_item(client, org, approved["id"])
    assert (item["status"], item["slot_source"]) == ("scheduled", "override")
    assert datetime.fromisoformat(item["scheduled_at"]) == slot
    # A slot on a draft is not an approval: the draft still never publishes (EV-1).
    assert (await get_item(client, org, draft["id"]))["status"] == "draft"
    clock.set(slot)
    await tick(rt)
    assert [str(call.request.item_id) for call in fake_channel(rt).calls] == [approved["id"]]


async def test_accepting_on_a_sold_out_event_is_the_one_approval_it_still_takes(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    signed_post: Any,
) -> None:
    await signed_post("/v1/events/evt-1001/changes", {"delivery_id": "d-1", "type": "sold_out"})
    draft = find_item(campaign, "social", "x", "mid")
    direct = await client.post(
        f"/v1/items/{draft['id']}/approve",
        json={"content_hash": draft["content_hash"], "facts_version": 1},
        headers=org.headers,
    )
    assert (direct.status_code, direct.json()["error"]) == (409, "event_sold_out")

    proposal = await propose_new_post(rt, campaign, clock.now() + SLOT_IN, "Sold out")
    response = await accept(
        client, org, proposal["id"], content_hash=proposal["proposed_content_hash"]
    )
    assert response.status_code == 200, response.text
    [approval] = await _approvals(rt, response.json()["target_item_id"])
    assert approval.content_hash == proposal["proposed_content_hash"]


async def test_a_landing_rewrite_keeps_the_facts_of_the_page(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    target = find_item(campaign, "landing")
    rewrite = {
        "meta_title": "A sharper title",
        "meta_description": target["content"]["meta_description"],
        "body_html": "<h1>Jazz</h1><p>A sharper page</p>",
        "json_ld": target["content"]["json_ld"],
    }
    proposal = await propose(
        rt,
        campaign,
        kind=ProposalKind.REWRITE,
        target_item_id=target["id"],
        proposed_content=rewrite,
    )
    # The facts, the poster and the template are promo-tor's: the proposal cannot change them.
    stored = {**target["content"], **rewrite}
    assert proposal["proposed_content"] == stored
    assert stored["facts"]["ticket_url"] == "https://host.test/tickets/evt-1001"
    response = await accept(
        client, org, proposal["id"], content_hash=proposal["proposed_content_hash"]
    )
    assert response.status_code == 200, response.text
    item = await get_item(client, org, target["id"])
    assert item["content"] == stored
    assert item["approval"]["content_hash"] == hashing.content_hash(stored)
