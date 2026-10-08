"""Whole campaigns through the console only (Phase B.1d; architecture §20.6).

Each scenario is what a tester does in a browser: it reads the console's pages and sends the
console's forms. No scenario calls the api, and none reads the database: the state of the
campaign is read from the campaign page. The console has no page for three things, so a scenario
does them directly: it moves the clock, it runs the worker's tick, and it gives the agent's fake
model its script. Each item goes to the recording fake channel.
"""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from html import unescape
from typing import Any

import httpx
import pytest

from promotor import worker
from promotor.config import Settings
from promotor.console import urls
from promotor.console.auth import FORM_TOKEN_FIELD
from promotor.hashing import content_hash
from promotor.runtime import Runtime
from tests.agenting import agent_on
from tests.console.conftest import TESTER, ApiCalls
from tests.fakes.agent_model import FakeAgentModel
from tests.fakes.clock import DEFAULT_START
from tests.scheduling import fake_channel

Submit = Any

# What the tester types in the new campaign form.
TYPED_EVENT = {
    "title": "Console Jazz Night",
    "description": "An evening of jazz in the courtyard.",
    "eventDate": "2026-12-01T19:30",
    "time_zone": "Europe/Madrid",
    "venue": "The Courtyard",
    "price": "€12",
    "category": "music",
    "imageUrl": "https://host.test/images/jazz.jpg",
    "email_list_id": "aud_123",
}
# The tester gives the email this time: an email has no default slot (architecture §10.1).
EMAIL_SLOT = {"scheduled_at": "2026-10-03T09:00", "time_zone": "UTC"}
# These go out when they are approved (architecture §10.1); each other item waits for its slot.
ON_APPROVAL = {"landing", "social · x · announce", "social · instagram · announce"}
LAST_CALL = "social · x · lastcall"
# An item that an accepted `new_post` proposal made has the variant `extra`.
REPLACEMENT = "social · x · extra"


@pytest.fixture
def settings(settings: Settings) -> Settings:
    # Every item goes to the recording fake channel, and the agent is on.
    return agent_on(settings)


@pytest.fixture
def model(rt: Runtime) -> FakeAgentModel:
    """The agent's model. Until a scenario gives it a script, every run ends with no proposal."""
    fake = FakeAgentModel()
    rt.agent_model_override = fake
    return fake


@pytest.fixture(autouse=True)
def console_only(model: FakeAgentModel, api_calls: ApiCalls) -> Any:
    """After each scenario: each request that reached the api came from the console, with the
    tester's name as the actor (architecture §19 item 53)."""
    yield
    assert len(api_calls) > 0
    assert {request.headers.get("X-Actor") for request in api_calls.requests} == {TESTER}


# --- What the tester sees ---------------------------------------------------------------------


@dataclass(frozen=True)
class Card:
    """One item as the campaign page shows it."""

    id: str
    name: str
    html: str

    @property
    def status(self) -> str:
        found = re.search(r'data-status="([a-z_]+)"', self.html)
        assert found, self.name
        return found[1]

    @property
    def content_hash(self) -> str:
        found = re.search(r'data-content-hash="([0-9a-f]{64})"', self.html)
        assert found, self.name
        return found[1]

    @property
    def slot(self) -> datetime:
        """The slot that the page shows, e.g. `2026-11-29 18:30 UTC`."""
        found = re.search(r'<span class="slot">([^<]+)</span>', self.html)
        assert found, f"{self.name} has no slot"
        day, clock, zone = found[1].split(" ")
        return datetime.fromisoformat(f"{day}T{clock}{zone.removeprefix('UTC') or '+00:00'}")

    @property
    def link(self) -> str | None:
        """The address of the published post, if the page links to one."""
        found = re.search(r'<a class="published-link" href="([^"]+)"', self.html)
        return unescape(found[1]) if found else None


Cards = dict[str, Card]


def cards_of(page: httpx.Response) -> Cards:
    """Each item of a campaign page that can be published, by its name on the page."""
    assert page.status_code == 200, page.text
    cards: Cards = {}
    for part in page.text.split('<section class="card item')[1:]:
        html = part.split("</section>")[0]
        found = re.search(r'data-item-id="([0-9a-f-]{36})"', html)
        # The values of the api that name the item (`social · x · announce`). They are in the
        # technical details of the card; the heading has the title in plain words.
        heading = re.search(r'<span class="item-kind">([^<]+)</span>', html)
        assert found and heading, html[:200]
        assert re.search(r'<h2 class="item-title"><a href="[^"]+">[^<]+</a></h2>', html), html[:300]
        name = unescape(heading[1]).strip()
        if name == "poster":
            continue
        assert name not in cards, name
        cards[name] = Card(found[1], name, html)
    return cards


def statuses(cards: Cards) -> dict[str, str]:
    return {name: card.status for name, card in cards.items()}


def campaign_id_of(path: str) -> str:
    found = re.fullmatch(r"/campaigns/([0-9a-f-]{36})", path)
    assert found, path
    return found[1]


# --- What the tester does ---------------------------------------------------------------------


@dataclass
class Browser:
    """The browser of a signed-in tester, on the page of one campaign."""

    console: httpx.AsyncClient
    submit: Submit
    sign_in: Any
    campaign_id: str

    @property
    def path(self) -> str:
        return urls.campaign(self.campaign_id)

    async def cards(self) -> Cards:
        page = await self.console.get(self.path)
        if page.status_code == 303 and page.headers["location"] == urls.LOGIN:
            # A session lasts seven days (architecture §19 item 52). A tester who comes back
            # after that time signs in again.
            assert (await self.sign_in(self.console)).status_code == 303
            page = await self.console.get(self.path)
        return cards_of(page)

    async def act(self, page: str, action: str, data: dict[str, Any] | None = None) -> str:
        """Send one form of a console page. The answer is the page that the browser goes to."""
        response = await self.submit(page, action, data)
        assert response.status_code == 303, response.text
        after = await self.console.get(response.headers["location"])
        assert after.status_code == 200, after.text
        return after.text

    async def approve(self, card: Card) -> None:
        text = await self.act(self.path, urls.item_approve(self.campaign_id, card.id))
        assert "The item is approved." in text

    async def approval_session(self, names: set[str] | None = None) -> Cards:
        """One review session: the tester approves each item (or each named item) and gives the
        email a time. Returns the items as the page shows them after it."""
        for name, card in (await self.cards()).items():
            if names is None or name in names:
                await self.approve(card)
        email = (await self.cards())["email"]
        if names is None or "email" in names:
            await self.act(
                self.path, urls.item_schedule(self.campaign_id, email.id), dict(EMAIL_SLOT)
            )
        return await self.cards()


@pytest.fixture
async def tester(console: httpx.AsyncClient, submit: Submit, sign_in: Any) -> Browser:
    """A tester who typed an event in the new campaign form and is now on its campaign page."""
    made = await submit(urls.CAMPAIGN_NEW, urls.CAMPAIGNS, TYPED_EVENT)
    assert made.status_code == 303, made.text
    path = made.headers["location"].split("?")[0]
    listed = await console.get(urls.CAMPAIGNS)
    assert f'<a href="{path}">Console Jazz Night</a>' in listed.text
    return Browser(console, submit, sign_in, campaign_id_of(path))


async def work(rt: Runtime, at: datetime | None = None) -> None:
    """One tick of the worker — every periodic task — at the clock's time, or at `at`."""
    if at is not None:
        rt.clock.set(at)  # type: ignore[attr-defined]  # the test clock; `Clock` has only `now`
    await worker.tick(rt, rt.clock.now())
    await worker.wait_for_background()


async def work_through(rt: Runtime, cards: Cards, names: set[str]) -> None:
    """The worker's tick at the slot of each named item, in the order of the slots."""
    for moment in sorted({cards[name].slot for name in names}):
        await work(rt, moment)


def posts(rt: Runtime) -> dict[str, dict[str, Any]]:
    """What the fake channel holds: the content of each post, by its address."""
    held = fake_channel(rt).posts
    by_address = {str(post.result.url): post.content for post in held}
    assert len(by_address) == len(held)
    return by_address


def assert_published_as_approved(rt: Runtime, cards: Cards, names: set[str]) -> None:
    """Each named item is `published`, the page links to its post, and the post has exactly the
    content that the page showed for the approval (D2). The channel holds no other post."""
    sent = posts(rt)
    links = {name: cards[name].link for name in names}
    assert {name: cards[name].status for name in names} == dict.fromkeys(names, "published")
    assert set(links.values()) == set(sent), links
    for name in names:
        link = links[name]
        assert link is not None
        assert content_hash(sent[link]) == cards[name].content_hash, name


# --- 1. From the form to each published item (architecture §20.6) -----------------------------


async def test_an_event_typed_in_the_form_is_approved_and_each_item_is_published(
    rt: Runtime, tester: Browser
) -> None:
    drafts = await tester.cards()
    assert set(drafts) == {
        "landing",
        "email",
        *(f"social · {platform} · {variant}" for platform in ("x", "instagram")
          for variant in ("announce", "mid", "lastcall")),
    }  # fmt: skip
    assert set(statuses(drafts).values()) == {"draft"}
    # Nothing is approved, so the worker publishes nothing (EV-1).
    await work(rt)
    assert posts(rt) == {}

    approved = await tester.approval_session()
    assert set(statuses(approved).values()) == {"scheduled"}
    # The approval did not change the content that the page showed.
    assert {name: card.content_hash for name, card in approved.items()} == {
        name: card.content_hash for name, card in drafts.items()
    }

    await work(rt)
    first = await tester.cards()
    assert_published_as_approved(rt, first, ON_APPROVAL)
    pending = set(first) - ON_APPROVAL
    assert {first[name].status for name in pending} == {"scheduled"}

    await work_through(rt, first, pending)
    assert_published_as_approved(rt, await tester.cards(), set(first))
    # A later tick sends nothing again (EV-6).
    await work(rt, rt.clock.now() + timedelta(days=1))
    assert len(fake_channel(rt).posts) == len(first)


# --- 2. A date change from the stand-in form ---------------------------------------------------


async def test_a_date_change_needs_each_pending_item_approved_again_before_it_is_published(
    rt: Runtime, tester: Browser
) -> None:
    approved = await tester.approval_session()
    await work(rt)
    pending = set(approved) - ON_APPROVAL

    # The event moves two weeks, an hour after the announce went out.
    rt.clock.set(DEFAULT_START + timedelta(hours=1))  # type: ignore[attr-defined]  # the test clock
    standin = urls.standin(tester.campaign_id)
    text = await tester.act(
        standin,
        urls.standin_event_change(tester.campaign_id),
        {"type": "updated", "eventDate": "2026-12-15T19:30:00+01:00"},
    )
    assert "Event change updated: accepted." in text and "facts version 2" in text

    changed = await tester.cards()
    assert {changed[name].status for name in pending} == {"needs_reapproval"}
    assert {changed[name].status for name in ON_APPROVAL} == {"published"}
    # The header of the campaign page has the new date, as a date for people.
    assert "Tuesday 15 December 2026, 19:30</time>" in (await tester.console.get(tester.path)).text
    # The old time of the email passes: nothing with the old date goes out (EV-4).
    await work(rt, approved["email"].slot)
    assert len(posts(rt)) == len(ON_APPROVAL)

    # The tester looks at each item again and approves it; the email gets a new time.
    for name in pending:
        await tester.approve(changed[name])
    email_at = rt.clock.now() + timedelta(days=1)
    await tester.act(
        tester.path,
        urls.item_schedule(tester.campaign_id, changed["email"].id),
        {"scheduled_at": email_at.strftime("%Y-%m-%dT%H:%M"), "time_zone": "UTC"},
    )
    again = await tester.cards()
    assert {again[name].status for name in pending} == {"scheduled"}
    # The slots follow the new date: the last call is 48 hours before it.
    assert again[LAST_CALL].slot == approved[LAST_CALL].slot + timedelta(days=14)

    await work_through(rt, again, pending)
    assert_published_as_approved(rt, await tester.cards(), set(again))


# --- 3. A sell-out, a proposal and its replacement --------------------------------------------


def _candidate(results: list[dict[str, Any]], platform: str, variant: str) -> str:
    """The ID of the candidate for this platform and variant in the latest regenerate result."""
    regenerated = [result for result in results if "candidates" in result][-1]
    for entry in regenerated["candidates"]:
        if entry["platform"] == platform and entry["variant"] == variant:
            found: str = entry["candidate_id"]
            return found
    raise AssertionError(f"no {platform}/{variant} candidate")


async def test_a_sell_out_raises_a_proposal_and_the_accepted_replacement_is_published(
    rt: Runtime, tester: Browser, model: FakeAgentModel
) -> None:
    approved = await tester.approval_session()
    await work(rt)
    pending = set(approved) - ON_APPROVAL
    last_call = approved[LAST_CALL]

    model.script = [
        [("get_campaign", {}), ("get_schedule", {})],
        [("regenerate_content", {"asset": "social", "tweak_hint": "Sold out: join the waitlist"})],
        lambda results: [
            (
                "create_proposal",
                {
                    "kind": "new_post",
                    "rationale": "The event sold out; the last call must not go out.",
                    "evidence": {"event_status": "sold_out"},
                    "candidate_id": _candidate(results, "x", "lastcall"),
                    "replaces_item_id": last_call.id,
                    "scheduled_at": last_call.slot.isoformat(),
                },
            )
        ],
        "Raised a replacement for the paused last call.",
    ]

    # The event sells out an hour after the announce went out.
    rt.clock.set(DEFAULT_START + timedelta(hours=1))  # type: ignore[attr-defined]  # the test clock
    text = await tester.act(
        urls.standin(tester.campaign_id),
        urls.standin_event_change(tester.campaign_id),
        {"type": "sold_out"},
    )
    assert "Event change sold_out: accepted." in text
    paused = await tester.cards()
    assert {paused[name].status for name in pending} == {"paused"}

    # The worker runs the agent, which only proposes: no item changed, nothing was sent (EV-11).
    proposals = urls.proposals(tester.campaign_id)
    assert "This campaign has no suggestions." in (await tester.console.get(proposals)).text
    await work(rt)
    assert statuses(await tester.cards()) == statuses(paused)
    assert len(posts(rt)) == len(ON_APPROVAL)
    page = await tester.console.get(proposals)
    assert 'data-status="open"' in page.text
    assert "The event sold out; the last call must not go out." in page.text
    assert "Sold out: join the waitlist" in page.text
    # The proposal links to the item that it replaces, on the campaign pages.
    assert f'href="{urls.item(tester.campaign_id, last_call.id)}"' in page.text

    # The tester accepts it on the proposals page. Accepting is the approval (EV-12).
    (accept,) = re.findall(r'action="([^"]+/accept)"', page.text)
    text = await tester.act(proposals, accept)
    assert "The suggestion is accepted." in text and 'data-status="accepted"' in text
    after = await tester.cards()
    replacement = after[REPLACEMENT]
    assert f'href="{urls.item(tester.campaign_id, replacement.id)}"' in text
    assert (after[LAST_CALL].id, after[LAST_CALL].status) == (last_call.id, "cancelled")
    assert (replacement.status, replacement.slot) == ("scheduled", last_call.slot)
    assert f"by <code>{TESTER}</code>" in replacement.html

    # Each slot passes: the replacement goes out, and nothing that was paused does.
    await work_through(rt, approved, pending)
    final = await tester.cards()
    assert_published_as_approved(rt, final, {*ON_APPROVAL, REPLACEMENT})
    link = final[REPLACEMENT].link
    assert link is not None
    assert "Sold out: join the waitlist" in posts(rt)[link]["text"]
    assert {final[name].status for name in pending - {LAST_CALL}} == {"paused"}


# --- 4. The kill switch ------------------------------------------------------------------------


async def test_the_kill_switch_stops_each_pending_item_and_nothing_is_published_after_it(
    rt: Runtime, tester: Browser, form_token: Any
) -> None:
    approved = await tester.approval_session()
    await work(rt)
    pending = set(approved) - ON_APPROVAL
    assert len(posts(rt)) == len(ON_APPROVAL)

    # "Stop all planned posts" opens the confirmation. The form of that page stops the posts.
    stop = urls.kill_switch(tester.campaign_id)
    assert (
        f'href="{stop}">Stop all planned posts</a>' in (await tester.console.get(tester.path)).text
    )
    text = await tester.act(stop, stop)
    assert f"All planned posts are stopped: {len(pending)} items are cancelled." in text
    stopped = await tester.cards()
    assert {stopped[name].status for name in pending} == {"cancelled"}

    # Each slot passes, and a later day too: nothing more is published (EV-5).
    await work_through(rt, approved, pending)
    await work(rt, rt.clock.now() + timedelta(days=1))
    final = await tester.cards()
    assert_published_as_approved(rt, final, ON_APPROVAL)
    assert {final[name].status for name in pending} == {"cancelled"}

    # An item that the kill switch stopped cannot be published now: the page shows no action
    # for it, and the api refuses a form that is sent all the same.
    publish = urls.item_publish_now(tester.campaign_id, final[LAST_CALL].id)
    assert "<form" not in final[LAST_CALL].html
    refused = await tester.console.post(
        publish, data={FORM_TOKEN_FIELD: form_token(tester.console)}
    )
    assert refused.status_code == 409, refused.text
    await work(rt)
    assert len(posts(rt)) == len(ON_APPROVAL)
