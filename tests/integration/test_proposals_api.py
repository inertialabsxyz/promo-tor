"""Proposals through the service and the public API (FR-17, FR-18; architecture §7, §14.4)."""

import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from tests.agenting import (
    accept,
    agent_on,
    get_proposal,
    list_proposals,
    propose,
    propose_new_post,
    reject,
)
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.helpers import Org, approve, find_item, get_item
from tests.scheduling import approve_and_publish_now, fake_channel, metric, set_slot, tick

from promotor.api.errors import ApiError
from promotor.config import Settings
from promotor.runtime import Runtime
from promotor.schemas.enums import Platform, ProposalKind
from promotor.webhooks import outbound

ZERO = "00000000-0000-0000-0000-000000000000"
SLOT_IN = timedelta(hours=6)


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return agent_on(settings)


# --- Create ----------------------------------------------------------------------------------


async def test_a_proposal_records_what_it_was_based_on(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
) -> None:
    created = metric("promotor_proposals_total", outcome="created")
    target = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    slot = clock.now() + SLOT_IN
    proposal = await propose(
        rt,
        campaign,
        kind=ProposalKind.RESCHEDULE,
        target_item_id=target["id"],
        proposed_scheduled_at=slot,
        rationale="  The mid-cycle post is too late for the sales pace.  ",
        evidence={"tickets_sold": 20, "capacity": 100},
    )
    body = await get_proposal(client, org, proposal["id"])
    assert body["campaign_id"] == campaign["id"]
    assert (body["kind"], body["status"]) == ("reschedule", "open")
    assert body["target_item_id"] == target["id"]
    assert body["base_version_id"] == target["current_version_id"]
    assert body["base_scheduled_at"] == target["scheduled_at"]
    assert (body["facts_version"], body["event_status"]) == (1, "active")
    assert body["rationale"] == "The mid-cycle post is too late for the sales pace."
    assert body["evidence"] == {"tickets_sold": 20, "capacity": 100}
    assert body["proposed_content"] is None and body["proposed_content_hash"] is None
    assert body["agent_run_id"] is not None
    assert body["decided_by"] is None and body["decided_at"] is None
    assert metric("promotor_proposals_total", outcome="created") == created + 1

    # The audit trail names the agent run; the host is told with IDs only (FR-13, FR-14).
    audit = await client.get(
        "/v1/audit", params={"action": "proposal.created"}, headers=org.headers
    )
    [entry] = audit.json()["entries"]
    assert (entry["actor_type"], entry["actor_ref"]) == ("agent", body["agent_run_id"])
    assert entry["item_id"] == target["id"]
    await outbound.deliver_due(rt, clock.now())
    [notification] = host.of_type("proposal.created")
    assert notification["data"] == {
        "proposal_id": proposal["id"],
        "campaign_id": campaign["id"],
        "host_event_ref": "evt-1001",
        "kind": "reschedule",
        "status": "open",
        "target_item_id": target["id"],
        "replaces_item_id": None,
        "platform": None,
        "proposed_scheduled_at": slot.isoformat(),
        "expire_reason": None,
    }


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        # A new post needs a platform, content and a slot, and has no target.
        ({"kind": ProposalKind.NEW_POST}, "validation_error"),
        ({"kind": ProposalKind.NEW_POST, "platform": Platform.X, "slot": 6}, "validation_error"),
        (
            {"kind": ProposalKind.NEW_POST, "platform": Platform.X, "content": {"text": "x"}},
            "validation_error",
        ),
        (
            {
                "kind": ProposalKind.NEW_POST,
                "platform": Platform.X,
                "content": {"text": ""},
                "slot": 6,
            },
            "invalid_content",
        ),
        (
            {
                "kind": ProposalKind.NEW_POST,
                "platform": Platform.X,
                "content": {"body": "x"},
                "slot": 6,
            },
            "invalid_content",
        ),
        (
            {
                "kind": ProposalKind.NEW_POST,
                "platform": Platform.X,
                "content": {"text": "x"},
                "slot": -1,
            },
            "slot_in_past",
        ),
        (
            {
                "kind": ProposalKind.NEW_POST,
                "platform": Platform.X,
                "content": {"text": "x"},
                "slot": 6,
                "target": "mid",
            },
            "validation_error",
        ),
        # The other kinds need a target; only a rewrite carries content.
        ({"kind": ProposalKind.REWRITE, "content": {"text": "x"}}, "validation_error"),
        ({"kind": ProposalKind.REWRITE, "target": "mid"}, "validation_error"),
        (
            {"kind": ProposalKind.REWRITE, "target": "mid", "content": {"text": "x"}, "slot": 6},
            "validation_error",
        ),
        ({"kind": ProposalKind.REWRITE, "target": "mid", "same_content": True}, "validation_error"),
        ({"kind": ProposalKind.RESCHEDULE, "target": "mid"}, "validation_error"),
        (
            {"kind": ProposalKind.RESCHEDULE, "target": "mid", "slot": 6, "content": {"text": "x"}},
            "validation_error",
        ),
        ({"kind": ProposalKind.RESCHEDULE, "target": "mid", "slot": -1}, "slot_in_past"),
        ({"kind": ProposalKind.PAUSE, "target": "mid", "slot": 6}, "validation_error"),
        # A draft cannot be paused, and the poster is not published at all.
        ({"kind": ProposalKind.PAUSE, "target": "mid"}, "not_pausable"),
        ({"kind": ProposalKind.PAUSE, "target": "poster"}, "validation_error"),
        ({"kind": ProposalKind.PAUSE, "target": ZERO}, "item_not_found"),
        ({"kind": ProposalKind.PAUSE, "target": "mid", "rationale": "  "}, "validation_error"),
        (
            {"kind": ProposalKind.PAUSE, "target": "mid", "evidence": {"note": "a\x00b"}},
            "validation_error",
        ),
    ],
)
async def test_a_proposal_that_breaks_a_rule_is_refused_and_nothing_is_stored(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    fields: dict[str, Any],
    error: str,
) -> None:
    mid = find_item(campaign, "social", "x", "mid")
    targets = {"mid": mid["id"], "poster": find_item(campaign, "poster")["id"], ZERO: ZERO}
    kwargs: dict[str, Any] = {"kind": fields["kind"]}
    if "platform" in fields:
        kwargs["platform"] = fields["platform"]
    if "content" in fields:
        kwargs["proposed_content"] = fields["content"]
    if fields.get("same_content"):
        kwargs["proposed_content"] = dict(mid["content"])
    if "slot" in fields:
        kwargs["proposed_scheduled_at"] = clock.now() + timedelta(hours=fields["slot"])
    if "target" in fields:
        kwargs["target_item_id"] = uuid.UUID(targets[fields["target"]])
    for name in ("rationale", "evidence"):
        if name in fields:
            kwargs[name] = fields[name]

    with pytest.raises(ApiError) as raised:
        await propose(rt, campaign, **kwargs)
    assert raised.value.code == error
    assert await list_proposals(client, org, campaign["id"]) == []


async def test_content_the_channel_would_refuse_is_refused_at_creation(
    rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    from promotor.channels.base import ConstraintViolation

    fake_channel(rt).violations = [ConstraintViolation("too_long", "over 280 characters", "text")]
    with pytest.raises(ApiError) as raised:
        await propose_new_post(rt, campaign, clock.now() + SLOT_IN, "x" * 400)
    assert raised.value.code == "constraint_violation"


async def test_no_proposal_is_made_for_a_cancelled_campaign(
    rt: Runtime, campaign: dict[str, Any], clock: FakeClock, signed_post: Any
) -> None:
    await signed_post("/v1/events/evt-1001/changes", {"delivery_id": "d-1", "type": "cancelled"})
    with pytest.raises(ApiError) as raised:
        await propose_new_post(rt, campaign, clock.now() + SLOT_IN)
    assert raised.value.code == "campaign_cancelled"


async def test_the_cap_counts_open_proposals_only(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    slot = clock.now() + SLOT_IN
    first, second, third = [
        await propose_new_post(rt, campaign, slot, f"Post {n}") for n in range(3)
    ]
    with pytest.raises(ApiError) as raised:
        await propose_new_post(rt, campaign, slot, "One too many")
    assert raised.value.code == "proposal_cap_reached"
    assert raised.value.details == {"open_proposals": 3, "max": 3}

    # A decision frees a place.
    assert (await reject(client, org, first["id"])).status_code == 200
    await propose_new_post(rt, campaign, slot, "Fits now")
    assert len(await list_proposals(client, org, campaign["id"], status="open")) == 3


# --- Read ------------------------------------------------------------------------------------


async def test_proposals_are_listed_oldest_first_and_filtered_by_status(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    slot = clock.now() + SLOT_IN
    first = await propose_new_post(rt, campaign, slot, "First")
    clock.advance(60)
    second = await propose_new_post(rt, campaign, slot, "Second")
    await reject(client, org, first["id"], "Not our tone")

    everything = await list_proposals(client, org, campaign["id"])
    assert [proposal["id"] for proposal in everything] == [first["id"], second["id"]]
    assert [p["id"] for p in await list_proposals(client, org, campaign["id"], status="open")] == [
        second["id"]
    ]
    rejected = await list_proposals(client, org, campaign["id"], status="rejected")
    assert [(p["id"], p["reject_reason"]) for p in rejected] == [(first["id"], "Not our tone")]
    bad = await client.get(
        f"/v1/campaigns/{campaign['id']}/proposals", params={"status": "maybe"}, headers=org.headers
    )
    assert bad.status_code == 400


async def test_unknown_proposals_and_campaigns_are_404(client: httpx.AsyncClient, org: Org) -> None:
    for method, path in (
        ("GET", f"/v1/campaigns/{ZERO}/proposals"),
        ("GET", f"/v1/proposals/{ZERO}"),
        ("POST", f"/v1/proposals/{ZERO}/accept"),
        ("POST", f"/v1/proposals/{ZERO}/reject"),
    ):
        response = await client.request(method, path, headers=org.headers)
        assert response.status_code == 404, (method, path, response.text)
    unauthenticated = await client.get(f"/v1/proposals/{ZERO}")
    assert unauthenticated.status_code == 401


# --- Review ----------------------------------------------------------------------------------


async def test_a_rejection_records_who_and_why_and_changes_nothing_else(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    rejected_before = metric("promotor_proposals_total", outcome="rejected")
    target = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    proposal = await propose(rt, campaign, kind=ProposalKind.PAUSE, target_item_id=target["id"])

    no_actor = await client.post(
        f"/v1/proposals/{proposal['id']}/reject",
        headers={"Authorization": f"Bearer {org.api_key}"},
    )
    assert (no_actor.status_code, no_actor.json()["error"]) == (400, "missing_actor")
    unknown = await client.post(
        f"/v1/proposals/{proposal['id']}/reject", json={"because": "x"}, headers=org.headers
    )
    assert unknown.status_code == 400

    response = await reject(client, org, proposal["id"])
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["status"], body["reject_reason"]) == ("rejected", None)
    assert (body["decided_by"], body["decided_at"] is not None) == ("staff-42", True)
    assert metric("promotor_proposals_total", outcome="rejected") == rejected_before + 1
    assert (await get_item(client, org, target["id"]))["status"] == "scheduled"

    for call in (reject(client, org, proposal["id"], "Again"), accept(client, org, proposal["id"])):
        again = await call
        assert (again.status_code, again.json()["error"]) == (409, "proposal_not_open")


async def test_an_accepted_reschedule_follows_the_normal_pipeline(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    accepted_before = metric("promotor_proposals_total", outcome="accepted")
    target = await approve(client, org, find_item(campaign, "email"))
    await set_slot(client, org, target["id"], clock.now() + timedelta(days=5))
    slot = clock.now() + SLOT_IN
    proposal = await propose(
        rt,
        campaign,
        kind=ProposalKind.RESCHEDULE,
        target_item_id=target["id"],
        proposed_scheduled_at=slot,
    )
    assert (await accept(client, org, proposal["id"])).status_code == 200
    assert metric("promotor_proposals_total", outcome="accepted") == accepted_before + 1
    await tick(rt)
    assert fake_channel(rt).calls == []
    clock.set(slot)
    await tick(rt)
    assert [str(call.request.item_id) for call in fake_channel(rt).calls] == [target["id"]]


async def test_a_failed_item_can_be_rescheduled_by_a_proposal(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    item = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    clock.advance(timedelta(hours=3))  # past the grace window
    await tick(rt)
    failed = await get_item(client, org, item["id"])
    assert (failed["status"], failed["failure_code"]) == ("failed", "missed_slot")

    slot = clock.now() + SLOT_IN
    proposal = await propose(
        rt,
        campaign,
        kind=ProposalKind.RESCHEDULE,
        target_item_id=item["id"],
        proposed_scheduled_at=slot,
    )
    assert (await accept(client, org, proposal["id"])).status_code == 200
    assert (await get_item(client, org, item["id"]))["status"] == "scheduled"
    clock.set(slot)
    await tick(rt)
    assert len(fake_channel(rt).posts) == 1
