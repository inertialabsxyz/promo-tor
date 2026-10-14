"""EV-7 — Schedule correctness.

Items publish at their scheduled time, time-zone aware, and a missed slot honours the grace
window: published late inside it, `failed` and reported outside it (FR-4, NFR-2). The schedule
is in the database, so it survives a restart.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.helpers import Org, approve, find_item, get_item
from tests.scheduling import fake_channel, fake_only, set_slot, tick

from promotor.config import Settings
from promotor.runtime import Runtime
from promotor.webhooks import outbound

SECOND = timedelta(seconds=1)
# Settings.publish_grace_seconds is 7200.
GRACE = timedelta(hours=2)


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return fake_only(settings)


def _sent(rt: Runtime) -> list[str]:
    return [str(call.request.item_id) for call in fake_channel(rt).calls]


async def _create(client: httpx.AsyncClient, org: Org, event: dict[str, Any]) -> dict[str, Any]:
    response = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


# --- Time zones -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("event_date", "last_call_utc"),
    [
        # 20:00 in Tokyo is 11:00 UTC.
        ("2026-12-01T20:00:00+09:00", datetime(2026, 11, 29, 11, 0, tzinfo=UTC)),
        # 19:30 in Paris is 18:30 UTC.
        ("2026-12-01T19:30:00+01:00", datetime(2026, 11, 29, 18, 30, tzinfo=UTC)),
        # 21:00 in Los Angeles is 05:00 UTC the next day.
        ("2026-12-01T21:00:00-08:00", datetime(2026, 11, 30, 5, 0, tzinfo=UTC)),
        ("2026-12-01T19:30:00Z", datetime(2026, 11, 29, 19, 30, tzinfo=UTC)),
    ],
)
async def test_the_last_call_goes_out_48_hours_before_the_event_wherever_it_is(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    event: dict[str, Any],
    clock: FakeClock,
    event_date: str,
    last_call_utc: datetime,
) -> None:
    campaign = await _create(client, org, {**event, "eventDate": event_date})
    lastcall = await approve(client, org, find_item(campaign, "social", "x", "lastcall"))
    assert datetime.fromisoformat(lastcall["scheduled_at"]) == last_call_utc

    clock.set(last_call_utc - SECOND)
    await tick(rt)
    assert _sent(rt) == []
    clock.set(last_call_utc)
    await tick(rt)
    assert _sent(rt) == [lastcall["id"]]
    published = await get_item(client, org, lastcall["id"])
    assert datetime.fromisoformat(published["published_at"]) == last_call_utc


@pytest.mark.parametrize(
    "slot",
    [
        "2026-10-10T18:00:00+02:00",
        "2026-10-11T01:00:00+09:00",
        "2026-10-10T09:00:00-07:00",
        "2026-10-10T16:00:00Z",
    ],
)
async def test_a_slot_is_an_instant_whatever_offset_staff_give_it_in(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    slot: str,
) -> None:
    # Four ways of writing 16:00 UTC on 10 October.
    instant = datetime(2026, 10, 10, 16, 0, tzinfo=UTC)
    email = await approve(client, org, find_item(campaign, "email"))
    scheduled = await set_slot(client, org, email["id"], slot)
    # Stored and returned with an explicit offset (FR-4).
    assert scheduled["scheduled_at"] == "2026-10-10T16:00:00Z"

    clock.set(instant - SECOND)
    await tick(rt)
    assert _sent(rt) == []
    clock.set(instant)
    await tick(rt)
    assert _sent(rt) == [email["id"]]


async def test_each_item_goes_out_at_its_own_slot_and_not_before(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    announce = await approve(client, org, find_item(campaign, "social", "x", "announce"))
    mid = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    lastcall = await approve(client, org, find_item(campaign, "social", "x", "lastcall"))
    email = await approve(client, org, find_item(campaign, "email"))
    await set_slot(client, org, email["id"], "2026-11-15T10:00:00+01:00")

    seen: list[tuple[str, list[str]]] = []
    for moment in (
        "2026-10-02T09:00:00Z",  # announce: on approval
        "2026-11-01T13:44:59Z",
        "2026-11-01T13:45:00Z",  # mid: halfway to the event
        "2026-11-15T08:59:59Z",
        "2026-11-15T09:00:00Z",  # email: the override
        "2026-11-29T18:29:59Z",
        "2026-11-29T18:30:00Z",  # last call: 48 hours before
    ):
        clock.set(datetime.fromisoformat(moment))
        await tick(rt)
        seen.append((moment, list(_sent(rt))))

    assert seen == [
        ("2026-10-02T09:00:00Z", [announce["id"]]),
        ("2026-11-01T13:44:59Z", [announce["id"]]),
        ("2026-11-01T13:45:00Z", [announce["id"], mid["id"]]),
        ("2026-11-15T08:59:59Z", [announce["id"], mid["id"]]),
        ("2026-11-15T09:00:00Z", [announce["id"], mid["id"], email["id"]]),
        ("2026-11-29T18:29:59Z", [announce["id"], mid["id"], email["id"]]),
        ("2026-11-29T18:30:00Z", [announce["id"], mid["id"], email["id"], lastcall["id"]]),
    ]


# --- A slot that has passed (architecture §6; inertialabsxyz/promo-tor#68) ------------------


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


async def test_no_item_is_approved_into_a_slot_that_has_passed(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    event: dict[str, Any],
    clock: FakeClock,
) -> None:
    # Made a day before the event: the last-call slot passed before the campaign existed. The
    # mid slot is later approved after it passed. Neither is approved, so neither waits forever.
    campaign = await _create(
        client, org, {**event, "eventDate": (clock.now() + timedelta(days=1)).isoformat()}
    )
    lastcall = find_item(campaign, "social", "x", "lastcall")
    mid = find_item(campaign, "social", "x", "mid")
    clock.advance(timedelta(hours=13))
    for item in (lastcall, mid):
        refused = await _approve(client, org, item)
        assert (refused.status_code, refused.json()["error"]) == (409, "slot_passed")
        assert (await get_item(client, org, item["id"]))["slot_passed"] is True
    await tick(rt)
    assert _sent(rt) == []

    # Approved to publish now, the item goes out at once and is not late.
    approved = await _approve(client, org, mid, publish_now=True)
    assert approved.status_code == 200, approved.text
    await tick(rt)
    assert _sent(rt) == [mid["id"]]
    published = await get_item(client, org, mid["id"])
    assert datetime.fromisoformat(published["published_at"]) == clock.now()


# --- The grace window (NFR-2) ---------------------------------------------------------------


@pytest.mark.parametrize("late_by", [timedelta(minutes=1), timedelta(hours=1), GRACE])
async def test_a_slot_missed_by_less_than_the_grace_window_is_published_late(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    late_by: timedelta,
) -> None:
    email = await approve(client, org, find_item(campaign, "email"))
    slot = clock.now() + timedelta(hours=1)
    await set_slot(client, org, email["id"], slot)
    # The worker was down when the slot passed.
    clock.set(slot + late_by)
    await tick(rt)
    assert _sent(rt) == [email["id"]]
    item = await get_item(client, org, email["id"])
    assert item["status"] == "published"
    assert datetime.fromisoformat(item["published_at"]) == slot + late_by


@pytest.mark.parametrize("late_by", [GRACE + SECOND, timedelta(days=3)])
async def test_a_slot_missed_by_more_than_the_grace_window_fails_and_is_reported(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
    late_by: timedelta,
) -> None:
    email = await approve(client, org, find_item(campaign, "email"))
    slot = clock.now() + timedelta(hours=1)
    await set_slot(client, org, email["id"], slot)
    clock.set(slot + late_by)
    await tick(rt)
    await tick(rt)

    assert _sent(rt) == []
    item = await get_item(client, org, email["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "missed_slot")
    assert item["published_at"] is None
    # Reported, not silently dropped.
    await outbound.deliver_due(rt, clock.now())
    [notification] = host.of_type("item.failed")
    assert notification["data"]["item_id"] == email["id"]
    assert notification["data"]["failure_code"] == "missed_slot"


async def test_the_grace_window_is_configuration(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    rt.settings.publish_grace_seconds = 60
    email = await approve(client, org, find_item(campaign, "email"))
    landing = find_item(campaign, "landing")
    slot = clock.now() + timedelta(hours=1)
    await set_slot(client, org, email["id"], slot)
    await set_slot(client, org, landing["id"], slot + timedelta(seconds=30))
    await approve(client, org, landing)
    clock.set(slot + timedelta(seconds=61))
    await tick(rt)
    # The email is 61 seconds late: outside the window. The landing page is 31 seconds late.
    assert _sent(rt) == [landing["id"]]
    assert (await get_item(client, org, email["id"]))["failure_code"] == "missed_slot"


# --- Restart mid-schedule (NFR-2) -----------------------------------------------------------


async def test_the_schedule_survives_a_restart_mid_campaign(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    announce = await approve(client, org, find_item(campaign, "social", "x", "announce"))
    mid = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    lastcall = await approve(client, org, find_item(campaign, "social", "x", "lastcall"))
    await tick(rt)
    assert _sent(rt) == [announce["id"]]

    # The worker is replaced (a deploy): a new runtime with nothing carried over in memory
    # but the channel the test observes.
    fake = fake_channel(rt)
    restarted = Runtime(
        settings=rt.settings, clock=rt.clock, sessionmaker=rt.sessionmaker, http=rt.http
    )
    restarted.adapters[fake.channel] = fake

    # It was down across the mid slot, and comes back 20 minutes after it.
    clock.set(datetime.fromisoformat(mid["scheduled_at"]) + timedelta(minutes=20))
    await tick(restarted)
    assert _sent(rt) == [announce["id"], mid["id"]]

    clock.set(datetime.fromisoformat(lastcall["scheduled_at"]) - SECOND)
    await tick(restarted)
    assert _sent(rt) == [announce["id"], mid["id"]]
    clock.advance(SECOND)
    await tick(restarted)
    # Each exactly once, in slot order; what went out before the restart is not sent again.
    assert _sent(rt) == [announce["id"], mid["id"], lastcall["id"]]
    for item in (announce, mid, lastcall):
        assert (await get_item(client, org, item["id"]))["status"] == "published"
