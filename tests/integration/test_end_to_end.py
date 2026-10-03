"""Whole campaigns, end to end (Phase A.8; requirements §7).

Every scenario drives promo-tor through its public API and the worker's tick, with the four real
channel adapters: the landing page on the in-memory asset store, email on `FakeResend`, and X and
Instagram on their fakes behind `httpx.MockTransport`. promo-kit, the host and the agent's model
are fakes too, and the clock is controlled. These are the seams that the phases built against
each other's stubs; no scenario calls a service function directly.
"""

from collections.abc import AsyncIterator, Callable
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.agenting import accept, get_campaign, list_proposals
from tests.conftest import SignedPost
from tests.emailing import MERGE_TAG, connect_email, list_connections
from tests.fakes import instagram as fake_instagram
from tests.fakes import resend as fake_resend
from tests.fakes import x as fake_x
from tests.fakes.agent_model import FakeAgentModel
from tests.fakes.asset_store import FakeAssetStore
from tests.fakes.clock import DEFAULT_START, FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.instagram import FakeInstagram
from tests.fakes.promokit import FakePromoKit
from tests.fakes.resend import FakeResend
from tests.fakes.x import FakeX
from tests.helpers import Org, approve, get_item
from tests.hosting import page_key
from tests.instagramming import (
    connect_instagram,
    instagram_settings,
    install_instagram_store,
    png,
    use_poster,
)
from tests.scheduling import publish_now, set_slot
from tests.xposting import connect_x, x_settings

from promotor import worker
from promotor.channels import instagram as instagram_channel
from promotor.config import Settings
from promotor.runtime import Runtime

CHANGES = "/v1/events/evt-1001/changes"
EVENT_AT = datetime.fromisoformat("2026-12-01T19:30:00+01:00")
# The default slots (architecture §10.1): halfway from creation to the event, and 48 hours before.
MID_AT = DEFAULT_START + (EVENT_AT - DEFAULT_START) / 2
LAST_CALL_AT = EVENT_AT - timedelta(hours=48)
EMAIL_AT = DEFAULT_START + timedelta(days=1)
PLATFORMS = ("x", "instagram")
VARIANTS = ("announce", "mid", "lastcall")

Items = dict[str, dict[str, Any]]


# --- The world outside promo-tor ----------------------------------------------------------------


@pytest.fixture
def settings(settings: Settings) -> Settings:
    """All four real channels, and the agent on. No key: no test can reach the real model."""
    return instagram_settings(x_settings(settings)).model_copy(
        update={"agent_enabled": True, "anthropic_api_key": None}
    )


@pytest.fixture
def resend() -> FakeResend:
    return FakeResend()


@pytest.fixture
def x(clock: FakeClock) -> FakeX:
    return FakeX(clock)


@pytest.fixture
def instagram(clock: FakeClock) -> FakeInstagram:
    return FakeInstagram(clock)


@pytest.fixture
def transport(
    promokit: FakePromoKit, host: FakeHost, resend: FakeResend, x: FakeX, instagram: FakeInstagram
) -> httpx.MockTransport:
    """Routes outbound HTTP to the fakes; any other destination fails the test."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "promokit.test":
            return promokit.handle(request)
        if request.url.host == "host.test":
            return host.handle(request)
        if request.url.host == fake_resend.HOST:
            return resend.handle(request)
        if request.url.host == fake_x.API_HOST:
            return x.handle(request)
        if request.url.host in fake_instagram.HOSTS:
            return instagram.handle(request)
        raise AssertionError(f"unexpected outbound request to {request.url}")

    return httpx.MockTransport(handler)


@pytest.fixture
def store(rt: Runtime, instagram: FakeInstagram) -> FakeAssetStore:
    return install_instagram_store(rt, instagram)


@pytest.fixture
def model(rt: Runtime) -> FakeAgentModel:
    """The agent's model. Until a scenario gives it a script, every run ends with no proposal."""
    fake = FakeAgentModel()
    rt.agent_model_override = fake
    return fake


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Instagram adapter waits between two reads of a container's status. Tests do not."""
    monkeypatch.setattr(instagram_channel, "STATUS_POLL_INTERVAL_SECONDS", 0)


@pytest.fixture
async def live(
    client: httpx.AsyncClient,
    org: Org,
    event: dict[str, Any],
    promokit: FakePromoKit,
    resend: FakeResend,
    x: FakeX,
    instagram: FakeInstagram,
    store: FakeAssetStore,
    model: FakeAgentModel,
) -> dict[str, Any]:
    """The organisation connected to all three providers, and a campaign for its event."""
    await connect_email(client, org)
    await connect_x(client, org, x)
    await connect_instagram(client, org, instagram)
    # promo-kit's poster is 1080 × 1350 (4:5), which Instagram accepts.
    use_poster(promokit, png(1080, 1350))
    response = await client.post(
        "/v1/campaigns", json={"event": event, "email_list_id": "aud_123"}, headers=org.headers
    )
    assert response.status_code == 201, response.text
    campaign: dict[str, Any] = response.json()
    return campaign


# --- What staff, the host and the worker do -----------------------------------------------------


def name_of(item: dict[str, Any]) -> str:
    return item["kind"] if item["platform"] is None else f"{item['platform']}/{item['variant']}"


async def approval_session(client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]) -> Items:
    """One review session (requirements §7): staff approve every item and give the email a time.
    Returns the items by name: `landing`, `email`, `x/announce`, `instagram/lastcall` …"""
    items: Items = {}
    for item in campaign["items"]:
        if item["kind"] == "poster":
            continue
        items[name_of(item)] = await approve(client, org, item)
    items["email"] = await set_slot(client, org, items["email"]["id"], EMAIL_AT)
    return items


async def refreshed(client: httpx.AsyncClient, org: Org, items: Items) -> Items:
    return {name: await get_item(client, org, item["id"]) for name, item in items.items()}


def statuses(items: Items) -> dict[str, str]:
    return {name: item["status"] for name, item in items.items()}


async def work(rt: Runtime, at: datetime | None = None) -> None:
    """One tick of the worker — every periodic task — at the clock's time, or at `at`."""
    if at is not None:
        rt.clock.set(at)  # type: ignore[attr-defined]  # the test clock; `Clock` has only `now`
    await worker.tick(rt, rt.clock.now())
    await worker.wait_for_background()


def x_texts(x: FakeX) -> list[str]:
    return list(x.sent_texts)


def captions(instagram: FakeInstagram) -> list[str]:
    return [post["caption"] for post in instagram.posts]


def text_of(items: Items, name: str) -> str:
    text: str = items[name]["content"]["text"]
    return text


def social(items: Items, variant: str) -> list[str]:
    return [f"{platform}/{variant}" for platform in PLATFORMS if f"{platform}/{variant}" in items]


def candidate(results: list[dict[str, Any]], platform: str, variant: str) -> str:
    """The ID of the candidate for this platform and variant in the latest regenerate result."""
    regenerated = [result for result in results if "candidates" in result][-1]
    for entry in regenerated["candidates"]:
        if entry["platform"] == platform and entry["variant"] == variant:
            found: str = entry["candidate_id"]
            return found
    raise AssertionError(f"no {platform}/{variant} candidate")


# --- 1. The user story --------------------------------------------------------------------------


async def test_one_approval_session_and_every_asset_goes_out_at_its_time(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    live: dict[str, Any],
    host: FakeHost,
    resend: FakeResend,
    x: FakeX,
    instagram: FakeInstagram,
    store: FakeAssetStore,
) -> None:
    items = await approval_session(client, org, live)
    assert set(statuses(items).values()) == {"scheduled"}
    for platform in PLATFORMS:
        assert datetime.fromisoformat(items[f"{platform}/mid"]["scheduled_at"]) == MID_AT
        assert datetime.fromisoformat(items[f"{platform}/lastcall"]["scheduled_at"]) == LAST_CALL_AT
    # Approval sends nothing: only the worker publishes.
    assert (x_texts(x), captions(instagram), resend.deliveries, store.puts) == ([], [], [], [])

    # The landing page and the announce posts go out at once.
    await work(rt)
    assert x_texts(x) == [text_of(items, "x/announce")]
    assert captions(instagram) == [text_of(items, "instagram/announce")]
    landing = await get_item(client, org, items["landing"]["id"])
    assert landing["published_url"] == store.public_url(page_key(live))
    page = store.text(page_key(live))
    assert items["landing"]["content"]["meta_title"] in page
    assert '"@type":"Event"' in page.replace(" ", "")
    assert resend.deliveries == []

    # The email goes out at the time staff chose, to the host's list, and to nobody by name.
    await work(rt, EMAIL_AT - timedelta(minutes=1))
    assert resend.deliveries == []
    await work(rt, EMAIL_AT)
    [delivery] = resend.deliveries
    assert delivery["segment_id"] == "aud_123"
    assert delivery["subject"] == items["email"]["content"]["subject"]
    assert MERGE_TAG in delivery["html"]

    # The mid-cycle and last-call posts go out at their slots and not before.
    await work(rt, MID_AT - timedelta(minutes=1))
    assert len(x_texts(x)) == len(captions(instagram)) == 1
    await work(rt, MID_AT)
    assert x_texts(x)[1:] == [text_of(items, "x/mid")]
    assert captions(instagram)[1:] == [text_of(items, "instagram/mid")]
    await work(rt, LAST_CALL_AT - timedelta(minutes=1))
    assert len(x_texts(x)) == len(captions(instagram)) == 2
    await work(rt, LAST_CALL_AT)
    assert x_texts(x)[2:] == [text_of(items, "x/lastcall")]
    assert captions(instagram)[2:] == [text_of(items, "instagram/lastcall")]

    # Everything is published, once, with the platform's own reference and link (FR-11).
    done = await refreshed(client, org, items)
    assert set(statuses(done).values()) == {"published"}
    assert all(item["published_ref"] for item in done.values())
    # A broadcast has no public address; everything else has one.
    assert [name for name, item in done.items() if not item["published_url"]] == ["email"]
    assert {done[f"x/{variant}"]["published_ref"] for variant in VARIANTS} == {
        post["id"] for post in x.posts
    }
    assert {done[f"instagram/{variant}"]["published_url"] for variant in VARIANTS} == {
        post["permalink"] for post in instagram.posts
    }
    assert len(store.puts_of(page_key(live))) == 1

    # The host heard of each publish (FR-13), and the audit trail has who approved (FR-14).
    await work(rt)
    told = host.of_type("item.published")
    assert {entry["data"]["item_id"] for entry in told} == {item["id"] for item in done.values()}
    assert len(told) == len(done) == 8
    assert all(delivery.signature_valid for delivery in host.deliveries)
    for action, actor_type in (("item.approved", "staff"), ("item.published", "system")):
        audit = await client.get("/v1/audit", params={"action": action}, headers=org.headers)
        entries = audit.json()["entries"]
        assert len(entries) == 8
        assert {entry["actor_type"] for entry in entries} == {actor_type}


# --- 2. A date change mid-campaign --------------------------------------------------------------


async def test_a_date_change_stops_what_is_pending_until_it_is_approved_again(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    live: dict[str, Any],
    event: dict[str, Any],
    host: FakeHost,
    resend: FakeResend,
    x: FakeX,
    instagram: FakeInstagram,
    signed_post: SignedPost,
) -> None:
    items = await approval_session(client, org, live)
    await work(rt)
    published = ["landing", "x/announce", "instagram/announce"]
    pending = [name for name in items if name not in published]
    before = await refreshed(client, org, items)

    # The event moves two weeks, an hour after the announce went out.
    await work(rt, DEFAULT_START + timedelta(hours=1))
    moved = {**event, "eventDate": "2026-12-15T19:30:00+01:00"}
    response = await signed_post(CHANGES, {"delivery_id": "d-1", "type": "updated", "event": moved})
    assert response.status_code == 200, response.text
    assert response.json()["facts_version"] == live["facts_version"] + 1

    after = await refreshed(client, org, items)
    assert {after[name]["status"] for name in pending} == {"needs_reapproval"}
    assert all(after[name]["approval"]["valid"] is False for name in pending)
    # What is already out is left exactly as it was (FR-6).
    for name in published:
        assert after[name] == {**before[name], "facts_version": live["facts_version"] + 1}

    # The old email time and the old mid-cycle and last-call slots pass: nothing stale goes out.
    for moment in (EMAIL_AT, MID_AT, LAST_CALL_AT):
        await work(rt, moment)
    assert x_texts(x) == [text_of(items, "x/announce")]
    assert captions(instagram) == [text_of(items, "instagram/announce")]
    assert resend.deliveries == []

    # The host was told what needs approval again, and which published items show the old date.
    assert {entry["data"]["item_id"] for entry in host.of_type("item.needs_reapproval")} == {
        items[name]["id"] for name in pending
    }
    [affected] = host.of_type("published_items.affected")
    assert affected["data"]["changed_facts"] == ["eventDate"]
    assert {entry["item_id"] for entry in affected["data"]["items"]} == {
        items[name]["id"] for name in published
    }

    # A screen that still shows the old date cannot approve; the current one can.
    last_call = after["x/lastcall"]
    stale = await client.post(
        f"/v1/items/{last_call['id']}/approve",
        json={"content_hash": last_call["content_hash"], "facts_version": live["facts_version"]},
        headers=org.headers,
    )
    assert stale.status_code == 409, stale.text
    again = await approve(client, org, last_call)
    new_slot = datetime.fromisoformat(again["scheduled_at"])
    assert (again["status"], new_slot) == ("scheduled", LAST_CALL_AT + timedelta(days=14))
    await work(rt, new_slot)
    assert x_texts(x) == [text_of(items, "x/announce"), text_of(items, "x/lastcall")]
    # Its Instagram twin was not approved again, and stays unpublished.
    assert captions(instagram) == [text_of(items, "instagram/announce")]


# --- 3. Cancellation mid-campaign ---------------------------------------------------------------


async def test_a_cancelled_event_publishes_nothing_more_and_its_page_says_so(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    live: dict[str, Any],
    host: FakeHost,
    resend: FakeResend,
    x: FakeX,
    instagram: FakeInstagram,
    store: FakeAssetStore,
    signed_post: SignedPost,
) -> None:
    items = await approval_session(client, org, live)
    await work(rt)
    published = ["landing", "x/announce", "instagram/announce"]
    key = page_key(live)
    assert "This event has been cancelled." not in store.text(key)

    await work(rt, DEFAULT_START + timedelta(hours=1))
    response = await signed_post(CHANGES, {"delivery_id": "d-1", "type": "cancelled"})
    assert response.status_code == 200, response.text

    # Without a tick in between: the page is replaced inside the cancellation (FR-6).
    assert "This event has been cancelled." in store.text(key)
    assert items["landing"]["content"]["meta_title"] not in store.text(key)
    after = await refreshed(client, org, items)
    assert statuses(after) == {
        name: "published" if name in published else "cancelled" for name in items
    }
    assert (await get_campaign(client, org, live["id"]))["status"] == "cancelled"

    # Every slot passes. Nothing further is sent to any channel (EV-5).
    for moment in (EMAIL_AT, MID_AT, LAST_CALL_AT):
        await work(rt, moment)
    assert x_texts(x) == [text_of(items, "x/announce")]
    assert captions(instagram) == [text_of(items, "instagram/announce")]
    assert resend.deliveries == []
    assert "This event has been cancelled." in store.text(key)
    assert statuses(await refreshed(client, org, items)) == statuses(after)

    # A cancelled item cannot be brought back.
    retry = await client.put(
        f"/v1/items/{items['x/mid']['id']}/schedule",
        json={"publish_now": True},
        headers=org.headers,
    )
    assert retry.status_code == 409, retry.text

    # The posts that are already out stay; the host is told which, so staff can decide (FR-6).
    [affected] = host.of_type("published_items.affected")
    assert affected["data"]["change"] == "cancelled"
    assert {entry["item_id"] for entry in affected["data"]["items"]} == {
        items[name]["id"] for name in published
    }
    assert (x.deleted, instagram.deleted) == (set(), set())


# --- 4. Sell-out --------------------------------------------------------------------------------


async def test_a_sell_out_pauses_what_is_pending_and_the_accepted_replacement_goes_out(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    live: dict[str, Any],
    host: FakeHost,
    resend: FakeResend,
    x: FakeX,
    instagram: FakeInstagram,
    model: FakeAgentModel,
    signed_post: SignedPost,
) -> None:
    items = await approval_session(client, org, live)
    await work(rt)
    published = ["landing", "x/announce", "instagram/announce"]
    pending = [name for name in items if name not in published]

    def replacement(results: list[dict[str, Any]], platform: str) -> tuple[str, dict[str, Any]]:
        original = items[f"{platform}/lastcall"]
        return (
            "create_proposal",
            {
                "kind": "new_post",
                "rationale": "The event sold out; the last call must not go out.",
                "evidence": {"event_status": "sold_out"},
                "candidate_id": candidate(results, platform, "lastcall"),
                "replaces_item_id": original["id"],
                "scheduled_at": original["scheduled_at"],
            },
        )

    model.script = [
        [("get_campaign", {}), ("get_schedule", {})],
        [("regenerate_content", {"asset": "social", "tweak_hint": "Sold out: join the waitlist"})],
        lambda results: [replacement(results, platform) for platform in PLATFORMS],
        "Raised a replacement for each paused last call.",
    ]

    # The event sells out an hour after the announce went out.
    rt.clock.set(DEFAULT_START + timedelta(hours=1))  # type: ignore[attr-defined]  # the test clock
    response = await signed_post(CHANGES, {"delivery_id": "d-1", "type": "sold_out"})
    assert response.status_code == 200, response.text
    paused = await refreshed(client, org, items)
    assert {paused[name]["status"] for name in pending} == {"paused"}
    assert all(paused[name]["approval"]["valid"] for name in pending)

    # The worker runs the agent, which only proposes: no item changed, nothing was sent.
    await work(rt)
    proposals = await list_proposals(client, org, live["id"], status="open")
    assert {proposal["platform"] for proposal in proposals} == set(PLATFORMS)
    assert {proposal["replaces_item_id"] for proposal in proposals} == {
        items["x/lastcall"]["id"],
        items["instagram/lastcall"]["id"],
    }
    assert statuses(await refreshed(client, org, items)) == statuses(paused)
    assert len((await get_campaign(client, org, live["id"]))["items"]) == len(live["items"])
    await work(rt)
    [paused_event] = host.of_type("items.paused")
    assert set(paused_event["data"]["item_ids"]) == {items[name]["id"] for name in pending}
    assert len(host.of_type("proposal.created")) == 2

    # Staff accept both, in one click each: accepting is the approval (FR-18, FR-19).
    replacements: Items = {}
    for proposal in proposals:
        accepted = await accept(
            client, org, proposal["id"], content_hash=proposal["proposed_content_hash"]
        )
        assert accepted.status_code == 200, accepted.text
        item = await get_item(client, org, accepted.json()["target_item_id"])
        assert (item["status"], item["approval"]["approved_by"]) == ("scheduled", "staff-42")
        assert item["content_hash"] == proposal["proposed_content_hash"]
        replacements[proposal["platform"]] = item
    originals = await refreshed(client, org, items)
    assert originals["x/lastcall"]["status"] == originals["instagram/lastcall"]["status"]
    assert originals["x/lastcall"]["status"] == "cancelled"

    # Every slot passes: the replacements go out, and nothing that was paused does.
    for moment in (EMAIL_AT, MID_AT, LAST_CALL_AT):
        await work(rt, moment)
    assert x_texts(x) == [text_of(items, "x/announce"), replacements["x"]["content"]["text"]]
    assert captions(instagram) == [
        text_of(items, "instagram/announce"),
        replacements["instagram"]["content"]["text"],
    ]
    assert "Sold out: join the waitlist" in replacements["x"]["content"]["text"]
    assert resend.deliveries == []
    for platform in PLATFORMS:
        final = await get_item(client, org, replacements[platform]["id"])
        assert (final["status"], final["origin"]) == ("published", "proposal")
    final_items = await refreshed(client, org, items)
    assert {final_items[name]["status"] for name in ("email", "x/mid", "instagram/mid")} == {
        "paused"
    }


# --- 5. A worker restart ------------------------------------------------------------------------


@pytest.fixture
async def restarted(
    rt: Runtime, engine: AsyncEngine, transport: httpx.MockTransport
) -> AsyncIterator[Callable[[], Runtime]]:
    """Start a new worker process: a new runtime with nothing of the old one in memory — new
    database sessions, a new HTTP client, new adapter instances. The database, the clock and the
    world outside (the asset store, the platforms) are the same."""
    clients: list[httpx.AsyncClient] = []

    def start() -> Runtime:
        http = httpx.AsyncClient(transport=transport)
        clients.append(http)
        return Runtime(
            settings=rt.settings,
            clock=rt.clock,
            sessionmaker=async_sessionmaker(engine, expire_on_commit=False),
            http=http,
            asset_store_override=rt.asset_store_override,
            agent_model_override=rt.agent_model_override,
        )

    yield start
    for http in clients:
        await http.aclose()


async def test_a_worker_restart_between_ticks_loses_nothing_and_duplicates_nothing(
    client: httpx.AsyncClient,
    org: Org,
    live: dict[str, Any],
    host: FakeHost,
    resend: FakeResend,
    x: FakeX,
    instagram: FakeInstagram,
    store: FakeAssetStore,
    restarted: Callable[[], Runtime],
) -> None:
    items = await approval_session(client, org, live)

    # A new worker for every tick, and two ticks at every moment: the second one finds the
    # first one's work in the database and repeats none of it.
    for moment in (DEFAULT_START, EMAIL_AT, MID_AT, LAST_CALL_AT):
        await work(restarted(), moment)
        await work(restarted(), moment)

    done = await refreshed(client, org, items)
    assert set(statuses(done).values()) == {"published"}
    assert x_texts(x) == [text_of(items, f"x/{variant}") for variant in VARIANTS]
    assert captions(instagram) == [text_of(items, f"instagram/{variant}") for variant in VARIANTS]
    assert len(resend.deliveries) == 1
    assert len(store.puts_of(page_key(live))) == 1
    # No item was tried twice, and the host heard of each publish exactly once.
    await work(restarted())
    told = [entry["data"]["item_id"] for entry in host.of_type("item.published")]
    assert sorted(told) == sorted(item["id"] for item in done.values())
    assert host.of_type("item.failed") == []


# --- 6. An expired connection -------------------------------------------------------------------


async def test_an_expired_connection_fails_only_its_own_channels_items(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    live: dict[str, Any],
    host: FakeHost,
    resend: FakeResend,
    x: FakeX,
    instagram: FakeInstagram,
) -> None:
    items = await approval_session(client, org, live)
    # The centre's access to X ends before anything is published.
    x.revoke_access()

    await work(rt)
    await work(rt, EMAIL_AT)
    await work(rt, MID_AT)
    after = await refreshed(client, org, items)
    assert statuses(after) == {
        "landing": "published",
        "email": "published",
        "x/announce": "failed",
        "x/mid": "failed",
        "x/lastcall": "scheduled",
        "instagram/announce": "published",
        "instagram/mid": "published",
        "instagram/lastcall": "scheduled",
    }
    # The status says what is wrong, and names no credential (FR-7).
    for name in ("x/announce", "x/mid"):
        assert after[name]["failure_code"] == "connection_expired"
        assert after[name]["failure_detail"]
        assert not any(token in after[name]["failure_detail"] for token in x.issued_tokens)
    connections = {entry["channel"]: entry for entry in await list_connections(client, org)}
    assert {name: entry["status"] for name, entry in connections.items()} == {
        "email": "connected",
        "x": "expired",
        "instagram": "connected",
    }
    assert x_texts(x) == []
    assert len(resend.deliveries) == 1

    await work(rt)
    failed = host.of_type("item.failed")
    assert {entry["data"]["item_id"] for entry in failed} == {
        items["x/announce"]["id"],
        items["x/mid"]["id"],
    }
    assert {entry["data"]["failure_code"] for entry in failed} == {"connection_expired"}

    # Staff connect X again and send the failed posts: the approvals still stand, so no new
    # approval is needed (architecture §6), and the last call goes out at its slot.
    await connect_x(client, org, x)
    for name in ("x/announce", "x/mid"):
        assert after[name]["approval"]["valid"] is True
        await publish_now(client, org, items[name]["id"])
    await work(rt)
    await work(rt, LAST_CALL_AT)
    assert sorted(x_texts(x)) == sorted(text_of(items, f"x/{variant}") for variant in VARIANTS)
    assert captions(instagram) == [text_of(items, f"instagram/{variant}") for variant in VARIANTS]
    assert set(statuses(await refreshed(client, org, items)).values()) == {"published"}
