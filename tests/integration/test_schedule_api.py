"""Slots, pause, resume, cancel and the kill switch (FR-4, FR-12; architecture §6, §7, §10.1)."""

import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from tests.conftest import EVENT, SignedPost
from tests.fakes.clock import FakeClock
from tests.helpers import Org, approve, find_item, force_published, get_item, make_org
from tests.scheduling import audit_actions, metric, post, publish_now, put_schedule, set_slot

from promotor.approvals import service as approvals
from promotor.db.models import Campaign, CampaignItem
from promotor.runtime import Runtime

CHANGES = "/v1/events/evt-1001/changes"
MID_SLOT = "2026-11-01T13:45:00Z"
LASTCALL_SLOT = "2026-11-29T18:30:00Z"


async def _has_valid_approval(rt: Runtime, item_id: str) -> bool:
    async with rt.sessionmaker() as session:
        item = await session.get_one(CampaignItem, uuid.UUID(item_id))
        return await approvals.valid_approval(session, item) is not None


async def _approve(
    client: httpx.AsyncClient, org: Org, item: dict[str, Any], **extra: Any
) -> httpx.Response:
    return await client.post(
        f"/v1/items/{item['id']}/approve",
        json={
            "content_hash": item["content_hash"],
            "facts_version": item["facts_version"],
            **extra,
        },
        headers=org.headers,
    )


async def _campaign(client: httpx.AsyncClient, org: Org, campaign_id: str) -> dict[str, Any]:
    response = await client.get(f"/v1/campaigns/{campaign_id}", headers=org.headers)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


# --- Default slots (§10.1) ------------------------------------------------------------------


async def test_a_new_campaign_gets_its_default_slots(campaign: dict[str, Any]) -> None:
    slots = {
        (item["kind"], item["variant"]): (item["scheduled_at"], item["slot_source"])
        for item in campaign["items"]
    }
    assert slots == {
        ("poster", None): (None, "none"),
        ("landing", None): (None, "on_approval"),
        ("email", None): (None, "none"),
        ("social", "announce"): (None, "on_approval"),
        ("social", "mid"): (MID_SLOT, "default"),
        ("social", "lastcall"): (LASTCALL_SLOT, "default"),
    }
    assert {item["status"] for item in campaign["items"]} == {"draft"}


async def test_a_campaign_for_an_event_with_no_date_leaves_mid_and_last_call_unslotted(
    client: httpx.AsyncClient, org: Org, event: dict[str, Any]
) -> None:
    del event["eventDate"]
    response = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    assert response.status_code == 201, response.text
    for variant in ("mid", "lastcall"):
        item = find_item(response.json(), "social", "x", variant)
        assert (item["scheduled_at"], item["slot_source"]) == (None, "default")
        approved = await approve(client, org, item)
        # No slot yet, and none has passed: the item waits for the date.
        assert (approved["status"], approved["slot_passed"]) == ("approved", False)


async def test_the_date_arriving_later_fills_in_the_default_slots(
    client: httpx.AsyncClient, org: Org, event: dict[str, Any], signed_post: SignedPost
) -> None:
    undated = {key: value for key, value in event.items() if key != "eventDate"}
    created = await client.post("/v1/campaigns", json={"event": undated}, headers=org.headers)
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "updated", "event": event})
    after = await _campaign(client, org, created.json()["id"])
    assert find_item(after, "social", "x", "mid")["scheduled_at"] == MID_SLOT
    assert find_item(after, "social", "x", "lastcall")["scheduled_at"] == LASTCALL_SLOT


# --- Approval and the late-approval rule (§6) -----------------------------------------------


@pytest.mark.parametrize(
    ("kind", "platform", "variant"), [("landing", None, None), ("social", "x", "announce")]
)
async def test_approving_an_on_approval_item_schedules_it_for_now(
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    clock: FakeClock,
    kind: str,
    platform: str | None,
    variant: str | None,
) -> None:
    clock.advance(timedelta(days=2))
    approved = await approve(client, org, find_item(campaign, kind, platform, variant))
    assert approved["status"] == "scheduled"
    assert approved["scheduled_at"] == "2026-10-04T09:00:00Z"
    assert approved["slot_source"] == "on_approval"


async def test_approving_an_item_that_has_a_slot_moves_it_straight_to_scheduled(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    before = metric("promotor_items_scheduled_total", channel="x")
    approved = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    assert (approved["status"], approved["scheduled_at"]) == ("scheduled", MID_SLOT)
    assert metric("promotor_items_scheduled_total", channel="x") == before + 1


async def test_approving_an_item_with_no_slot_leaves_it_approved(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], clock: FakeClock
) -> None:
    approved = await approve(client, org, find_item(campaign, "email"))
    assert (approved["status"], approved["scheduled_at"]) == ("approved", None)
    # The email waits for staff to give it a time; no slot has passed.
    clock.advance(timedelta(days=40))
    assert (await get_item(client, org, approved["id"]))["slot_passed"] is False


async def test_an_item_whose_slot_passed_is_not_approved(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], clock: FakeClock
) -> None:
    mid = find_item(campaign, "social", "x", "mid")
    assert mid["slot_passed"] is False
    clock.advance(timedelta(days=40))
    late = await get_item(client, org, mid["id"])
    assert (late["status"], late["slot_passed"]) == ("draft", True)

    # Nothing is published late because of a late approval, and nothing is approved that would
    # never go out: the host is told why.
    response = await _approve(client, org, late)
    assert response.status_code == 409
    assert response.json() == {
        "error": "slot_passed",
        "details": {
            "item_id": mid["id"],
            "scheduled_at": "2026-11-01T13:45:00+00:00",
            "slot_source": "default",
        },
    }
    after = await get_item(client, org, mid["id"])
    assert (after["status"], after["approval"]) == ("draft", None)
    assert await audit_actions(client, org, mid["id"]) == []

    # A new slot first, then the approval.
    slot = clock.now() + timedelta(hours=3)
    rescheduled = await set_slot(client, org, mid["id"], slot)
    assert (rescheduled["status"], rescheduled["slot_passed"]) == ("draft", False)
    approved = await approve(client, org, rescheduled)
    assert approved["status"] == "scheduled"
    assert approved["scheduled_at"] == "2026-11-11T12:00:00Z"


async def test_an_item_whose_slot_passed_can_be_approved_to_publish_now(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], clock: FakeClock
) -> None:
    mid = find_item(campaign, "social", "x", "mid")
    clock.advance(timedelta(days=40))
    response = await _approve(client, org, mid, publish_now=True)
    assert response.status_code == 200, response.text
    now = response.json()
    assert (now["status"], now["slot_passed"]) == ("scheduled", False)
    assert (now["scheduled_at"], now["slot_source"]) == ("2026-11-11T09:00:00Z", "override")
    assert await audit_actions(client, org, mid["id"]) == ["item.approved"]


async def test_a_failed_item_whose_slot_passed_is_not_approved_again(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    from promotor.db.session import session_scope

    mid = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    async with session_scope(rt.sessionmaker) as session:
        row = await session.get_one(CampaignItem, uuid.UUID(mid["id"]))
        await approvals.void_for_item(session, row.id, reason="test", now=clock.now())
        row.status = "failed"
        row.failure_code = "approval_invalid"
    clock.advance(timedelta(days=40))
    failed = await get_item(client, org, mid["id"])
    assert (failed["status"], failed["slot_passed"]) == ("failed", True)
    response = await _approve(client, org, failed)
    assert (response.status_code, response.json()["error"]) == (409, "slot_passed")


@pytest.mark.parametrize("hours_before", [47, 1])
async def test_a_campaign_made_after_a_default_slot_gets_no_slot_for_it(
    client: httpx.AsyncClient,
    org: Org,
    event: dict[str, Any],
    clock: FakeClock,
    hours_before: int,
) -> None:
    # The event is less than 48 hours away: the last-call slot has passed before the campaign
    # exists. The item gets no slot, and says why.
    event["eventDate"] = (clock.now() + timedelta(hours=hours_before)).isoformat()
    response = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    assert response.status_code == 201, response.text
    lastcall = find_item(response.json(), "social", "x", "lastcall")
    assert (lastcall["scheduled_at"], lastcall["slot_source"]) == (None, "passed")
    assert lastcall["slot_passed"] is True
    mid = find_item(response.json(), "social", "x", "mid")
    assert (mid["slot_source"], mid["slot_passed"]) == ("default", False)

    refused = await _approve(client, org, lastcall)
    assert refused.status_code == 409
    assert refused.json() == {
        "error": "slot_passed",
        "details": {"item_id": lastcall["id"], "scheduled_at": None, "slot_source": "passed"},
    }
    slotted = await set_slot(client, org, lastcall["id"], clock.now() + timedelta(minutes=30))
    assert (slotted["slot_source"], slotted["slot_passed"]) == ("override", False)
    assert (await approve(client, org, slotted))["status"] == "scheduled"


async def test_a_passed_default_slot_comes_back_when_the_event_moves_later(
    client: httpx.AsyncClient,
    org: Org,
    event: dict[str, Any],
    clock: FakeClock,
    signed_post: SignedPost,
) -> None:
    event["eventDate"] = "2026-10-03T19:30:00+01:00"
    created = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    lastcall = find_item(created.json(), "social", "x", "lastcall")
    assert lastcall["slot_source"] == "passed"

    later = {**event, "eventDate": "2026-12-01T19:30:00+01:00"}
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "updated", "event": later})
    after = await get_item(client, org, lastcall["id"])
    assert (after["scheduled_at"], after["slot_source"]) == (LASTCALL_SLOT, "default")
    assert after["slot_passed"] is False


async def test_an_on_approval_item_approved_again_later_goes_out_at_the_new_approval(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], clock: FakeClock
) -> None:
    announce = find_item(campaign, "social", "x", "announce")
    await approve(client, org, announce)
    edited = await client.put(
        f"/v1/items/{announce['id']}/content",
        json={"content": {"text": "Second thoughts"}},
        headers=org.headers,
    )
    assert edited.json()["status"] == "draft"
    clock.advance(timedelta(hours=5))
    again = await approve(client, org, edited.json())
    assert (again["status"], again["scheduled_at"]) == ("scheduled", "2026-10-02T14:00:00Z")


# --- Overrides and publish now (FR-4) -------------------------------------------------------


async def test_an_override_on_a_draft_takes_effect_when_it_is_approved(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    email = find_item(campaign, "email")
    # Given in the venue's local time: stored and returned as the same instant.
    slotted = await set_slot(client, org, email["id"], "2026-11-20T10:00:00+01:00")
    assert slotted["status"] == "draft"
    assert slotted["scheduled_at"] == "2026-11-20T09:00:00Z"
    assert slotted["slot_source"] == "override"

    approved = await approve(client, org, slotted)
    assert (approved["status"], approved["scheduled_at"]) == ("scheduled", "2026-11-20T09:00:00Z")


async def test_overriding_a_scheduled_item_moves_its_slot(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    mid = await approve(client, org, find_item(campaign, "social", "instagram", "mid"))
    moved = await set_slot(client, org, mid["id"], "2026-11-05T08:00:00Z")
    assert moved["status"] == "scheduled"
    assert (moved["scheduled_at"], moved["slot_source"]) == ("2026-11-05T08:00:00Z", "override")
    assert moved["approval"]["valid"] is True
    assert await audit_actions(client, org, mid["id"]) == ["item.approved", "item.slot_set"]


async def test_an_override_survives_an_event_date_change_and_a_default_is_recomputed(
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    overridden = find_item(campaign, "social", "x", "mid")
    await set_slot(client, org, overridden["id"], "2026-11-05T08:00:00Z")

    moved = {**event, "eventDate": "2026-12-15T19:30:00+01:00"}
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "updated", "event": moved})

    after = await _campaign(client, org, campaign["id"])
    kept = find_item(after, "social", "x", "mid")
    assert (kept["scheduled_at"], kept["slot_source"]) == ("2026-11-05T08:00:00Z", "override")
    default_mid = find_item(after, "social", "instagram", "mid")
    assert (default_mid["scheduled_at"], default_mid["slot_source"]) == (
        "2026-11-08T13:45:00Z",
        "default",
    )
    for platform in ("x", "instagram"):
        lastcall = find_item(after, "social", platform, "lastcall")
        assert lastcall["scheduled_at"] == "2026-12-13T18:30:00Z"


async def test_an_item_that_does_not_depend_on_the_date_follows_its_recomputed_slot(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: SignedPost,
    clock: FakeClock,
) -> None:
    from sqlalchemy import update

    from promotor.db.session import session_scope

    lastcall = await approve(client, org, find_item(campaign, "social", "x", "lastcall"))
    assert lastcall["status"] == "scheduled"
    async with session_scope(rt.sessionmaker) as session:
        await session.execute(
            update(CampaignItem)
            .where(CampaignItem.id == uuid.UUID(lastcall["id"]))
            .values(depends_on=["title"])
        )

    later = {**event, "eventDate": "2026-12-15T19:30:00+01:00"}
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "updated", "event": later})
    kept = await get_item(client, org, lastcall["id"])
    assert (kept["status"], kept["scheduled_at"]) == ("scheduled", "2026-12-13T18:30:00Z")

    # The event is brought forward so far that the new last-call slot has already passed: the
    # item is held as `approved` rather than sent late, and the host is shown why.
    clock.advance(timedelta(days=1))
    sooner = {**event, "eventDate": "2026-10-04T19:30:00+01:00"}
    await signed_post(CHANGES, {"delivery_id": "d-2", "type": "updated", "event": sooner})
    held = await get_item(client, org, lastcall["id"])
    assert (held["status"], held["scheduled_at"]) == ("approved", None)
    assert (held["slot_source"], held["slot_passed"]) == ("passed", True)
    assert held["approval"]["valid"] is True

    # Staff publish it now: it needs no new approval.
    now = await publish_now(client, org, lastcall["id"])
    assert (now["status"], now["slot_passed"]) == ("scheduled", False)


async def test_publish_now_schedules_an_approved_item_for_now(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], clock: FakeClock
) -> None:
    email = await approve(client, org, find_item(campaign, "email"))
    clock.advance(90)
    now = await publish_now(client, org, email["id"])
    assert now["status"] == "scheduled"
    assert (now["scheduled_at"], now["slot_source"]) == ("2026-10-02T09:01:30Z", "override")


@pytest.mark.parametrize("status", ["draft", "paused"])
async def test_publish_now_needs_an_approved_item(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], status: str
) -> None:
    email = find_item(campaign, "email")
    if status == "paused":
        await approve(client, org, email)
        await post(client, org, f"/v1/items/{email['id']}/pause")
    response = await put_schedule(client, org, email["id"], {"publish_now": True})
    assert response.status_code == 409
    assert response.json() == {
        "error": "not_approved",
        "details": {"item_id": email["id"], "status": status},
    }
    assert (await get_item(client, org, email["id"]))["scheduled_at"] is None


async def test_a_slot_in_the_past_is_a_400(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    email = find_item(campaign, "email")
    response = await put_schedule(
        client, org, email["id"], {"scheduled_at": "2026-10-02T08:59:59+00:00"}
    )
    assert response.status_code == 400
    assert response.json()["error"] == "slot_in_past"
    assert (await get_item(client, org, email["id"]))["scheduled_at"] is None


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"publish_now": False},
        {"scheduled_at": "2026-11-20T10:00:00+01:00", "publish_now": True},
        {"scheduled_at": "2026-11-20T10:00:00"},
        {"scheduled_at": "soon"},
        {"scheduled_at": "2026-11-20T10:00:00+01:00", "recipient": "someone@example.com"},
    ],
)
async def test_a_malformed_schedule_request_is_a_400(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], body: dict[str, Any]
) -> None:
    response = await put_schedule(client, org, find_item(campaign, "email")["id"], body)
    assert response.status_code == 400
    assert response.json()["error"] == "validation_error"


async def test_a_published_or_cancelled_item_and_the_poster_cannot_be_scheduled(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    published = await approve(client, org, find_item(campaign, "landing"))
    await force_published(rt, published["id"])
    cancelled = find_item(campaign, "email")
    await post(client, org, f"/v1/items/{cancelled['id']}/cancel")
    poster = find_item(campaign, "poster")
    for item, status in ((published, "published"), (cancelled, "cancelled"), (poster, "draft")):
        response = await put_schedule(
            client, org, item["id"], {"scheduled_at": "2026-11-20T10:00:00Z"}
        )
        assert response.status_code == 409
        assert response.json() == {
            "error": "not_schedulable",
            "details": {"item_id": item["id"], "status": status},
        }


async def _fail(rt: Runtime, item_id: str, *, void: bool = False) -> None:
    """Fail a scheduled item the way the pipeline does when its slot is missed."""
    from promotor.campaigns import lifecycle
    from promotor.db.session import session_scope
    from promotor.schemas.enums import FailureCode

    async with session_scope(rt.sessionmaker) as session:
        item = await session.get_one(CampaignItem, uuid.UUID(item_id))
        lifecycle.mark_failed(item, FailureCode.MISSED_SLOT)
        if void:
            await approvals.void_for_item(session, item.id, reason="test", now=rt.clock.now())


@pytest.mark.parametrize("body", [{"publish_now": True}, {"scheduled_at": "2026-11-20T09:00:00Z"}])
async def test_a_failed_item_whose_approval_stands_can_be_given_a_new_slot(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], body: dict[str, Any]
) -> None:
    mid = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    await _fail(rt, mid["id"])
    response = await put_schedule(client, org, mid["id"], body)
    assert response.status_code == 200
    retried = response.json()
    assert (retried["status"], retried["failure_code"]) == ("scheduled", None)
    assert retried["approval"]["valid"] is True


async def test_a_failed_item_without_a_valid_approval_stays_failed(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    mid = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    await _fail(rt, mid["id"], void=True)
    assert (await put_schedule(client, org, mid["id"], {"publish_now": True})).status_code == 409
    slotted = await set_slot(client, org, mid["id"], "2026-11-20T09:00:00Z")
    assert (slotted["status"], slotted["failure_code"]) == ("failed", "missed_slot")
    # Approving it again is what schedules it.
    again = await approve(client, org, slotted)
    assert (again["status"], again["scheduled_at"]) == ("scheduled", "2026-11-20T09:00:00Z")


# --- Pause and resume -----------------------------------------------------------------------


async def test_pause_holds_an_item_and_resume_returns_it_to_where_it_was(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    scheduled = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    approved = await approve(client, org, find_item(campaign, "email"))

    for item, was in ((scheduled, "scheduled"), (approved, "approved")):
        paused = await post(client, org, f"/v1/items/{item['id']}/pause")
        assert paused.status_code == 200
        assert (paused.json()["status"], paused.json()["paused_from"]) == ("paused", was)
        # A paused item holds its approval (FR-5).
        assert paused.json()["approval"]["valid"] is True
        assert await _has_valid_approval(rt, item["id"])

        resumed = await post(client, org, f"/v1/items/{item['id']}/resume")
        assert resumed.status_code == 200
        assert (resumed.json()["status"], resumed.json()["paused_from"]) == (was, None)

    assert (await get_item(client, org, scheduled["id"]))["scheduled_at"] == MID_SLOT
    assert await audit_actions(client, org, scheduled["id"]) == [
        "item.approved",
        "item.paused",
        "item.resumed",
    ]


async def test_an_item_whose_slot_passed_while_paused_is_not_resumed(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], clock: FakeClock
) -> None:
    mid = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    await post(client, org, f"/v1/items/{mid['id']}/pause")
    clock.advance(timedelta(days=40))
    assert (await get_item(client, org, mid["id"]))["slot_passed"] is True
    response = await post(client, org, f"/v1/items/{mid['id']}/resume")
    assert response.status_code == 409
    assert response.json() == {
        "error": "slot_passed",
        "details": {
            "item_id": mid["id"],
            "scheduled_at": "2026-11-01T13:45:00+00:00",
            "slot_source": "default",
        },
    }
    held = await get_item(client, org, mid["id"])
    assert (held["status"], held["paused_from"]) == ("paused", "scheduled")

    # A new slot first, then the resume.
    await set_slot(client, org, mid["id"], clock.now() + timedelta(hours=3))
    resumed = (await post(client, org, f"/v1/items/{mid['id']}/resume")).json()
    assert (resumed["status"], resumed["scheduled_at"]) == ("scheduled", "2026-11-11T12:00:00Z")


async def test_an_item_whose_slot_passed_while_paused_can_be_resumed_to_publish_now(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], clock: FakeClock
) -> None:
    mid = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    await post(client, org, f"/v1/items/{mid['id']}/pause")
    clock.advance(timedelta(days=40))
    response = await client.post(
        f"/v1/items/{mid['id']}/resume", json={"publish_now": True}, headers=org.headers
    )
    assert response.status_code == 200, response.text
    resumed = response.json()
    assert (resumed["status"], resumed["slot_passed"]) == ("scheduled", False)
    assert (resumed["scheduled_at"], resumed["slot_source"]) == ("2026-11-11T09:00:00Z", "override")


async def test_a_malformed_resume_request_is_a_400(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    mid = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    await post(client, org, f"/v1/items/{mid['id']}/pause")
    response = await client.post(
        f"/v1/items/{mid['id']}/resume", json={"publish_now": "later"}, headers=org.headers
    )
    assert (response.status_code, response.json()["error"]) == (400, "validation_error")


async def test_a_slot_set_while_paused_takes_effect_on_resume(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    email = await approve(client, org, find_item(campaign, "email"))
    await post(client, org, f"/v1/items/{email['id']}/pause")
    held = await set_slot(client, org, email["id"], "2026-11-20T09:00:00Z")
    assert held["status"] == "paused"
    resumed = (await post(client, org, f"/v1/items/{email['id']}/resume")).json()
    assert (resumed["status"], resumed["scheduled_at"]) == ("scheduled", "2026-11-20T09:00:00Z")


async def test_an_item_paused_by_the_sell_out_can_be_resumed(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], signed_post: SignedPost
) -> None:
    lastcall = await approve(client, org, find_item(campaign, "social", "x", "lastcall"))
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "sold_out"})
    assert (await get_item(client, org, lastcall["id"]))["status"] == "paused"
    resumed = await post(client, org, f"/v1/items/{lastcall['id']}/resume")
    assert (resumed.json()["status"], resumed.json()["scheduled_at"]) == (
        "scheduled",
        LASTCALL_SLOT,
    )


async def test_only_an_approved_or_scheduled_item_can_be_paused(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    for item in (find_item(campaign, "email"), find_item(campaign, "poster")):
        response = await post(client, org, f"/v1/items/{item['id']}/pause")
        assert response.status_code == 409
        assert response.json()["error"] == "invalid_transition"


async def test_only_a_paused_item_can_be_resumed(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    approved = await approve(client, org, find_item(campaign, "email"))
    response = await post(client, org, f"/v1/items/{approved['id']}/resume")
    assert response.status_code == 409
    assert response.json()["error"] == "invalid_transition"
    assert (await get_item(client, org, approved["id"]))["status"] == "approved"


# --- Cancel one item ------------------------------------------------------------------------


async def test_cancelling_an_item_is_final_and_voids_its_approval(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    mid = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    response = await post(client, org, f"/v1/items/{mid['id']}/cancel")
    assert response.status_code == 200
    cancelled = response.json()
    assert cancelled["status"] == "cancelled"
    assert cancelled["approval"]["valid"] is False
    assert cancelled["approval"]["void_reason"] == "item_cancelled"
    assert not await _has_valid_approval(rt, mid["id"])
    assert await audit_actions(client, org, mid["id"]) == ["item.approved", "item.cancelled"]

    # Final: it cannot be cancelled again, approved, resumed or given a slot.
    for path in ("cancel", "resume", "pause"):
        again = await post(client, org, f"/v1/items/{mid['id']}/{path}")
        assert again.status_code == 409
    approve_again = await client.post(
        f"/v1/items/{mid['id']}/approve",
        json={"content_hash": mid["content_hash"], "facts_version": mid["facts_version"]},
        headers=org.headers,
    )
    assert approve_again.status_code == 409
    # The other items of the campaign are untouched.
    after = await _campaign(client, org, campaign["id"])
    assert [item["status"] for item in after["items"]].count("cancelled") == 1


async def test_a_draft_can_be_cancelled_and_a_published_item_cannot(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    draft = find_item(campaign, "email")
    assert (await post(client, org, f"/v1/items/{draft['id']}/cancel")).json()[
        "status"
    ] == "cancelled"

    published = await approve(client, org, find_item(campaign, "landing"))
    await force_published(rt, published["id"])
    response = await post(client, org, f"/v1/items/{published['id']}/cancel")
    assert response.status_code == 409
    assert (await get_item(client, org, published["id"]))["status"] == "published"


# --- Kill switch (FR-12) --------------------------------------------------------------------


async def _second_event_campaign(client: httpx.AsyncClient, org: Org) -> dict[str, Any]:
    other = {**EVENT, "host_event_ref": "evt-2002", "title": "Autumn Choir"}
    response = await client.post("/v1/campaigns", json={"event": other}, headers=org.headers)
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_the_event_kill_switch_cancels_every_pending_item_of_that_event_only(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    other = await _second_event_campaign(client, org)
    other_mid = await approve(client, org, find_item(other, "social", "x", "mid"))

    published = await approve(client, org, find_item(campaign, "landing"))
    await force_published(rt, published["id"])
    scheduled = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    approved = await approve(client, org, find_item(campaign, "email"))
    paused = await approve(client, org, find_item(campaign, "social", "x", "lastcall"))
    await post(client, org, f"/v1/items/{paused['id']}/pause")

    clock.advance(60)
    response = await post(client, org, "/v1/events/evt-1001/cancel-pending")
    assert response.status_code == 200
    body = response.json()
    assert body["campaign_ids"] == [campaign["id"]]
    # Every publishable item but the published one: 8 items, 1 published.
    assert len(body["cancelled_item_ids"]) == 7
    assert {scheduled["id"], approved["id"], paused["id"]} <= set(body["cancelled_item_ids"])

    after = await _campaign(client, org, campaign["id"])
    statuses = {item["id"]: item["status"] for item in after["items"]}
    assert statuses[published["id"]] == "published"
    assert statuses[find_item(campaign, "poster")["id"]] == "draft"
    assert sorted(statuses.values()).count("cancelled") == 7
    # The campaign stays active, stamped with the time of the kill switch (architecture §14.4).
    assert after["status"] == "active"
    assert after["kill_switch_at"] == "2026-10-02T09:01:00Z"
    for item_id in (scheduled["id"], approved["id"], paused["id"]):
        assert not await _has_valid_approval(rt, item_id)
    cancelled = await get_item(client, org, scheduled["id"])
    assert cancelled["approval"]["void_reason"] == "kill_switch"
    assert await audit_actions(client, org, scheduled["id"]) == [
        "item.approved",
        "item.cancelled",
    ]

    # The other event is untouched.
    untouched = await _campaign(client, org, other["id"])
    assert untouched["kill_switch_at"] is None
    assert (await get_item(client, org, other_mid["id"]))["status"] == "scheduled"

    audit = await client.get("/v1/audit", params={"action": "kill_switch"}, headers=org.headers)
    [entry] = audit.json()["entries"]
    assert entry["actor_ref"] == "staff-42"
    assert entry["detail"] == {
        "scope": "event",
        "host_event_ref": "evt-1001",
        "campaign_ids": [campaign["id"]],
        "cancelled_items": 7,
    }


async def test_the_event_kill_switch_covers_every_campaign_of_the_event(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], event: dict[str, Any]
) -> None:
    second = (await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)).json()
    response = await post(client, org, "/v1/events/evt-1001/cancel-pending")
    assert response.json()["campaign_ids"] == sorted([campaign["id"], second["id"]])
    assert len(response.json()["cancelled_item_ids"]) == 16


async def test_the_organisation_kill_switch_cancels_every_pending_item_of_the_organisation(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    other = await _second_event_campaign(client, org)
    await approve(client, org, find_item(other, "social", "x", "mid"))
    await approve(client, org, find_item(campaign, "social", "x", "announce"))

    stranger = await make_org(rt, "Another centre")
    theirs = (
        await client.post("/v1/campaigns", json={"event": EVENT}, headers=stranger.headers)
    ).json()
    their_mid = await approve(client, stranger, find_item(theirs, "social", "x", "mid"))

    response = await post(client, org, "/v1/organisation/cancel-pending")
    assert response.status_code == 200
    body = response.json()
    assert body["campaign_ids"] == sorted([campaign["id"], other["id"]])
    assert len(body["cancelled_item_ids"]) == 16
    for mine in (campaign, other):
        after = await _campaign(client, org, mine["id"])
        assert {i["status"] for i in after["items"] if i["kind"] != "poster"} == {"cancelled"}
        assert after["kill_switch_at"] is not None

    # Another organisation's campaigns are out of reach.
    assert (await get_item(client, stranger, their_mid["id"]))["status"] == "scheduled"
    async with rt.sessionmaker() as session:
        their_campaign = await session.scalar(
            select(Campaign).where(Campaign.id == uuid.UUID(theirs["id"]))
        )
    assert their_campaign is not None and their_campaign.kill_switch_at is None


async def test_the_kill_switch_with_nothing_pending_cancels_nothing(
    client: httpx.AsyncClient, org: Org
) -> None:
    response = await post(client, org, "/v1/organisation/cancel-pending")
    assert response.status_code == 200
    assert response.json() == {"campaign_ids": [], "cancelled_item_ids": []}


async def test_the_event_kill_switch_for_an_unknown_event_is_a_404(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    assert (await post(client, org, "/v1/events/evt-nope/cancel-pending")).status_code == 404
    # Another organisation cannot reach this one's event by its reference.
    stranger = await make_org(rt, "Another centre")
    response = await post(client, stranger, "/v1/events/evt-1001/cancel-pending")
    assert response.status_code == 404
    after = await _campaign(client, org, campaign["id"])
    assert after["kill_switch_at"] is None


async def test_the_kill_switch_does_not_deadlock_with_a_pipeline_holding_an_item(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    import asyncio

    from promotor.audit import service as audit
    from promotor.auth import SYSTEM_ACTOR

    email = await approve(client, org, find_item(campaign, "email"))
    async with rt.sessionmaker() as session:
        # The pipeline's order: lock the item, then write an audit record for it, which takes
        # a key-share lock on the campaign row.
        await session.scalar(
            select(CampaignItem).where(CampaignItem.id == uuid.UUID(email["id"])).with_for_update()
        )
        # The kill switch's order: the campaign, then its items — it now waits for the item.
        kill = asyncio.create_task(post(client, org, "/v1/organisation/cancel-pending"))
        await asyncio.sleep(0.3)
        assert not kill.done()
        await asyncio.wait_for(
            audit.record(
                session,
                organisation_id=org.id,
                campaign_id=uuid.UUID(campaign["id"]),
                item_id=uuid.UUID(email["id"]),
                action="item.published",
                actor=SYSTEM_ACTOR,
                at=rt.clock.now(),
            ),
            timeout=5,
        )
        await session.commit()
    response = await asyncio.wait_for(kill, timeout=5)
    assert response.status_code == 200
    assert email["id"] in response.json()["cancelled_item_ids"]


# --- Auth and organisation scoping ----------------------------------------------------------

ZERO = "00000000-0000-0000-0000-000000000000"
ITEM_CALLS: list[tuple[str, str, dict[str, Any] | None]] = [
    ("PUT", "/v1/items/{id}/schedule", {"scheduled_at": "2030-01-01T10:00:00+00:00"}),
    ("PUT", "/v1/items/{id}/schedule", {"publish_now": True}),
    ("POST", "/v1/items/{id}/pause", None),
    ("POST", "/v1/items/{id}/resume", None),
    ("POST", "/v1/items/{id}/cancel", None),
]


@pytest.mark.parametrize(("method", "path", "body"), ITEM_CALLS)
async def test_an_item_of_another_organisation_or_no_item_is_a_404(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    method: str,
    path: str,
    body: dict[str, Any] | None,
) -> None:
    stranger = await make_org(rt, "Another centre")
    email = await approve(client, org, find_item(campaign, "email"))
    for item_id, headers in ((email["id"], stranger.headers), (ZERO, org.headers)):
        response = await client.request(method, path.format(id=item_id), json=body, headers=headers)
        assert response.status_code == 404
        assert response.json()["error"] == "item_not_found"
    assert (await get_item(client, org, email["id"]))["status"] == "approved"


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        *ITEM_CALLS,
        ("POST", "/v1/events/evt-1001/cancel-pending", None),
        ("POST", "/v1/organisation/cancel-pending", None),
    ],
)
async def test_every_schedule_route_needs_an_api_key(
    client: httpx.AsyncClient, method: str, path: str, body: dict[str, Any] | None
) -> None:
    response = await client.request(method, path.format(id=ZERO), json=body)
    assert response.status_code == 401
