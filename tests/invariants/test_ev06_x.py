"""EV-6 — Idempotent publishing, on the X channel.

A retry after a timeout or an error yields exactly one post (FR-5, NFR-2). X has no idempotency
key, so this rests on asking first: the time of the first attempt is saved in the checkpoint
before anything is sent, and every later attempt looks for the approved text among the posts the
account made since then. X's refusal of duplicate text is the second line: it is taken as
"already published" (architecture §10.3, §11).

`FakeX` does not refuse duplicates unless a test turns that on — posting the same text twice
makes two posts — so every "exactly one" below is the adapter's and the pipeline's doing.
"""

from typing import Any

import httpx
import pytest
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.promokit import FakePromoKit
from tests.fakes.x import CREATE, TIMELINE, FakeX
from tests.helpers import Org, get_item
from tests.scheduling import adapter_checkpoint, attempts, tick
from tests.xposting import connect_x, post_due, x_settings, x_transport

from promotor.config import Settings
from promotor.runtime import Runtime
from promotor.webhooks import outbound

LINKED_TEXT = "Jazz & blues <live> — book: https://centre.example/events/jazz?ref=x&v=1 ❤️"


@pytest.fixture
def x(clock: FakeClock) -> FakeX:
    return FakeX(clock)


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return x_settings(settings)


@pytest.fixture
def transport(promokit: FakePromoKit, host: FakeHost, x: FakeX) -> httpx.MockTransport:
    return x_transport(promokit, host, x)


@pytest.fixture
async def post(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], x: FakeX
) -> dict[str, Any]:
    """The campaign's X announce post: connected, approved and due now."""
    await connect_x(client, org, x)
    return await post_due(client, org, campaign)


def _past_timeout(rt: Runtime, clock: FakeClock) -> None:
    clock.advance(rt.settings.publishing_timeout_seconds + 1)


def _api_calls(x: FakeX) -> list[str]:
    """The calls made to publish, without the two that connected the account."""
    return x.operations()[2:]


async def _assert_posted_once(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, post: dict[str, Any]
) -> dict[str, Any]:
    """The item is published, the account has exactly one post with its text, and more ticks
    post nothing more."""
    for _ in range(3):
        await tick(rt)
    item = await get_item(client, org, post["id"])
    assert item["status"] == "published"
    assert x.sent_texts == [post["content"]["text"]]
    [created] = x.posts
    assert item["published_ref"] == created["id"]
    assert item["published_url"] == f"https://x.com/thecentre/status/{created['id']}"
    return item


async def test_a_published_post_is_never_posted_again(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    for _ in range(5):
        await tick(rt)
        clock.advance(600)
    await _assert_posted_once(client, org, rt, x, post)
    assert _api_calls(x) == [CREATE]
    assert len(await attempts(rt, post["id"])) == 1


async def test_a_timeout_after_x_accepted_the_post_yields_exactly_one_post(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    post: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
) -> None:
    # X made the post, but its answer never arrived.
    x.time_out(CREATE, applied=True)
    started = clock.now()
    await tick(rt)
    assert (await get_item(client, org, post["id"]))["status"] == "publishing"
    assert len(x.posts) == 1
    # The time of the attempt was saved before the send.
    [attempt] = await attempts(rt, post["id"])
    assert adapter_checkpoint(attempt) == {"attempted_at": started.isoformat()}

    _past_timeout(rt, clock)
    await _assert_posted_once(client, org, rt, x, post)
    # Recovery looked for the text among the account's posts since the attempt, found it, and
    # recorded it. No second post.
    assert _api_calls(x) == [CREATE, TIMELINE]
    [lookup] = x.of(TIMELINE)
    assert lookup.path == "/2/users/2244994945/tweets"
    assert lookup.query["start_time"] < started.strftime("%Y-%m-%dT%H:%M:%SZ")
    [attempt] = await attempts(rt, post["id"])
    assert attempt.outcome == "published"
    await outbound.deliver_due(rt, rt.clock.now())
    assert len(host.of_type("item.published")) == 1


async def test_a_timeout_before_x_acted_is_retried_and_yields_exactly_one_post(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    x.time_out(CREATE, applied=False)
    await tick(rt)
    assert (await get_item(client, org, post["id"]))["status"] == "publishing"
    assert x.posts == []

    _past_timeout(rt, clock)
    await _assert_posted_once(client, org, rt, x, post)
    # Recovery asked and found nothing; the retry asked again, then posted.
    assert _api_calls(x) == [CREATE, TIMELINE, TIMELINE, CREATE]


async def test_a_post_x_took_but_answered_with_an_error_is_not_posted_again(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    x.fail(CREATE, "service_unavailable", applied=True)
    await tick(rt)
    # A passing error: back to `scheduled` for the next tick — which asks before it posts.
    assert (await get_item(client, org, post["id"]))["status"] == "scheduled"

    clock.advance(30)
    await _assert_posted_once(client, org, rt, x, post)
    assert _api_calls(x) == [CREATE, TIMELINE]


async def test_a_post_x_made_without_returning_its_id_is_found_not_posted_again(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    x.respond(CREATE, httpx.Response(201, json={"data": {}}), applied=True)
    await tick(rt)
    assert (await get_item(client, org, post["id"]))["status"] == "scheduled"

    clock.advance(30)
    await _assert_posted_once(client, org, rt, x, post)
    assert _api_calls(x) == [CREATE, TIMELINE]


async def test_a_post_with_a_link_and_markup_is_recognised_as_x_stores_it(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    campaign: dict[str, Any],
    clock: FakeClock,
) -> None:
    """X stores the link as a `t.co` URL and `&`, `<`, `>` as entities. The post must still be
    recognised as the approved text, or recovery would post it a second time."""
    await connect_x(client, org, x)
    post = await post_due(client, org, campaign, text=LINKED_TEXT)
    x.time_out(CREATE, applied=True)
    await tick(rt)
    [stored] = x.posts
    assert "https://t.co/" in stored["text"] and "&amp;" in stored["text"]
    assert stored["text"] != LINKED_TEXT

    _past_timeout(rt, clock)
    await _assert_posted_once(client, org, rt, x, post)
    assert _api_calls(x) == [CREATE, TIMELINE]


async def test_another_post_on_the_account_is_not_mistaken_for_the_item(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    x.time_out(CREATE, applied=False)
    await tick(rt)
    # Staff post something else by hand while the item waits for recovery.
    x.add_post("Doors open at seven tonight")
    x.add_post(post["content"]["text"] + " (updated)")

    _past_timeout(rt, clock)
    for _ in range(3):
        await tick(rt)

    item = await get_item(client, org, post["id"])
    assert item["status"] == "published"
    # The item's own post was made — once — and that is the one recorded.
    assert x.sent_texts.count(post["content"]["text"]) == 1
    assert item["published_ref"] == x.posts[-1]["id"]


async def test_repeated_failures_still_yield_one_post(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    x.fail(CREATE, "rate_limited", times=3)
    for _ in range(3):
        await tick(rt)
        clock.advance(30)
    assert x.posts == []

    await _assert_posted_once(client, org, rt, x, post)
    all_attempts = await attempts(rt, post["id"])
    assert len(all_attempts) == 4
    keys = {attempt.idempotency_key for attempt in all_attempts}
    assert keys == {f"{post['id']}:{post['current_version_id']}"}
    # Every attempt carried the first attempt's time forward.
    assert len({attempt.checkpoint["attempted_at"] for attempt in all_attempts}) == 1


async def test_two_workers_recovering_the_same_post_post_it_once(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    x.time_out(CREATE, applied=False)
    await tick(rt)
    _past_timeout(rt, clock)
    other = Runtime(
        settings=rt.settings,
        clock=rt.clock,
        sessionmaker=rt.sessionmaker,
        http=rt.http,
        adapters=rt.adapters,
    )
    await tick(rt)
    await tick(other)
    await _assert_posted_once(client, org, rt, x, post)


# --- X's duplicate-content refusal ---------------------------------------------------------------


async def test_xs_duplicate_refusal_is_taken_as_already_published(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    """X took the post but does not list it yet, so asking first finds nothing and the retry
    posts again. X refuses the duplicate; the item is then recorded from the post X has."""
    x.reject_duplicates = True
    x.time_out(CREATE, applied=True)
    await tick(rt)
    x.lists_new_posts = False

    _past_timeout(rt, clock)
    await tick(rt)
    # Refused as a duplicate, and still not listed: nothing is concluded yet.
    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("scheduled", None)
    assert _api_calls(x) == [CREATE, TIMELINE, TIMELINE, CREATE, TIMELINE]
    assert len(x.posts) == 1

    x.lists_new_posts = True
    clock.advance(30)
    await _assert_posted_once(client, org, rt, x, post)
    assert len(x.of(CREATE)) == 2


async def test_a_duplicate_refusal_on_the_first_try_records_the_post_x_already_has(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    """The same text is already on the account from before the item's first attempt — staff
    posted it by hand. X refuses a second copy, and the item points at the one that exists."""
    x.reject_duplicates = True
    earlier = x.add_post(post["content"]["text"])
    clock.advance(3600)

    await tick(rt)

    item = await get_item(client, org, post["id"])
    assert item["status"] == "published"
    assert item["published_ref"] == earlier["id"]
    assert len(x.posts) == 1
    # Found by looking at the account's latest posts, with no lower time bound.
    assert _api_calls(x) == [CREATE, TIMELINE]
    assert "start_time" not in x.of(TIMELINE)[0].query
