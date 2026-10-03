"""EV-6 — Idempotent publishing, on the Instagram channel.

A retry after a timeout or an error yields exactly one post (FR-5, NFR-2). Instagram has no
idempotency key, so this rests on the checkpoint: the container ID is saved before the container
is published, and every later attempt reads the container's status before it does anything. A
`PUBLISHED` container is never published again — its post is found among the account's media —
and a second container is made only when the first is unknown or can no longer be published
(architecture §10.3, §11).

`FakeInstagram` does not refuse to publish a container twice — that would make two posts — so
every "exactly one" below is the adapter's and the pipeline's doing.
"""

from typing import Any

import httpx
import pytest
from tests.fakes.asset_store import FakeAssetStore
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.instagram import CREATE, LIMIT, LIST, MEDIA, PUBLISH, STATUS, FakeInstagram
from tests.fakes.promokit import FakePromoKit
from tests.helpers import Org, get_item
from tests.instagramming import (
    connect_instagram,
    instagram_settings,
    instagram_transport,
    install_instagram_store,
    post_due,
)
from tests.scheduling import adapter_checkpoint, attempts, tick

from promotor.channels import instagram as channel
from promotor.config import Settings
from promotor.runtime import Runtime
from promotor.webhooks import outbound

CONNECT_CALLS = 3


@pytest.fixture
def instagram(clock: FakeClock) -> FakeInstagram:
    return FakeInstagram(clock)


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return instagram_settings(settings)


@pytest.fixture
def transport(
    promokit: FakePromoKit, host: FakeHost, instagram: FakeInstagram
) -> httpx.MockTransport:
    return instagram_transport(promokit, host, instagram)


@pytest.fixture
def store(rt: Runtime, instagram: FakeInstagram) -> FakeAssetStore:
    return install_instagram_store(rt, instagram)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(channel, "STATUS_POLL_INTERVAL_SECONDS", 0)


@pytest.fixture
async def post(
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    instagram: FakeInstagram,
    store: FakeAssetStore,
) -> dict[str, Any]:
    """The campaign's Instagram announce post: connected, approved and due now."""
    await connect_instagram(client, org, instagram)
    return await post_due(client, org, campaign)


def _past_timeout(rt: Runtime, clock: FakeClock) -> None:
    clock.advance(rt.settings.publishing_timeout_seconds + 1)


def _api_calls(instagram: FakeInstagram) -> list[str]:
    """The calls made to publish, without the three that connected the account."""
    return instagram.operations()[CONNECT_CALLS:]


async def _assert_posted_once(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
) -> dict[str, Any]:
    """The item is published, the account has exactly one post with its caption, and more ticks
    publish nothing more."""
    for _ in range(3):
        await tick(rt)
    item = await get_item(client, org, post["id"])
    assert item["status"] == "published"
    [published] = instagram.posts
    assert published["caption"] == post["content"]["text"]
    assert item["published_ref"] == published["id"]
    assert item["published_url"] == published["permalink"]
    return item


async def test_a_published_post_is_never_published_again(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    for _ in range(5):
        await tick(rt)
        clock.advance(600)
    await _assert_posted_once(client, org, rt, instagram, post)
    assert _api_calls(instagram) == [LIMIT, CREATE, STATUS, PUBLISH, MEDIA]
    assert len(await attempts(rt, post["id"])) == 1


async def test_a_timeout_after_the_container_was_published_yields_exactly_one_post(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
) -> None:
    # Instagram published the container, but its answer never arrived.
    instagram.time_out(PUBLISH, applied=True)
    started = clock.now()
    await tick(rt)
    assert (await get_item(client, org, post["id"]))["status"] == "publishing"
    assert len(instagram.posts) == 1
    # The container was saved before the publish call; the post's ID is not known.
    [container] = instagram.containers.values()
    [attempt] = await attempts(rt, post["id"])
    assert adapter_checkpoint(attempt) == {
        "attempted_at": started.isoformat(),
        "container_id": container["id"],
    }

    _past_timeout(rt, clock)
    await _assert_posted_once(client, org, rt, instagram, post)
    # Recovery read the container's status, saw `PUBLISHED`, and found the post among the
    # account's media since the attempt. No second publish, no second container.
    assert _api_calls(instagram) == [LIMIT, CREATE, STATUS, PUBLISH, STATUS, LIST]
    [lookup] = instagram.of(LIST)
    assert int(lookup.query["since"]) < int(started.timestamp())
    [attempt] = await attempts(rt, post["id"])
    assert attempt.outcome == "published"
    await outbound.deliver_due(rt, rt.clock.now())
    assert len(host.of_type("item.published")) == 1


async def test_a_timeout_after_the_container_was_created_yields_exactly_one_post(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    # Instagram made the container, but its answer — the container's ID — never arrived.
    instagram.time_out(CREATE, applied=True)
    await tick(rt)
    assert (await get_item(client, org, post["id"]))["status"] == "publishing"
    assert len(instagram.containers) == 1
    assert instagram.posts == []
    [attempt] = await attempts(rt, post["id"])
    assert "container_id" not in adapter_checkpoint(attempt)

    _past_timeout(rt, clock)
    await _assert_posted_once(client, org, rt, instagram, post)
    # No container was recorded, so none was published: recovery asks Instagram nothing, and
    # the retry makes the container it publishes. The lost one is never published.
    assert _api_calls(instagram) == [LIMIT, CREATE, LIMIT, CREATE, STATUS, PUBLISH, MEDIA]
    lost, used = instagram.containers.values()
    assert (lost["published"], used["published"]) == (False, True)


async def test_a_timeout_before_instagram_published_is_retried_with_the_same_container(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    instagram.time_out(PUBLISH, applied=False)
    await tick(rt)
    assert (await get_item(client, org, post["id"]))["status"] == "publishing"
    assert instagram.posts == []

    _past_timeout(rt, clock)
    await _assert_posted_once(client, org, rt, instagram, post)
    # Recovery asked and saw the container unpublished; the retry asked again, then published
    # that same container. No second one was made.
    assert _api_calls(instagram) == [
        LIMIT, CREATE, STATUS, PUBLISH, STATUS, STATUS, STATUS, PUBLISH, MEDIA,
    ]  # fmt: skip
    assert len(instagram.containers) == 1


async def test_a_container_instagram_published_but_answered_with_an_error_is_not_published_again(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    instagram.fail(PUBLISH, "service_unavailable", applied=True)
    await tick(rt)
    # A passing error: back to `scheduled` for the next tick — which asks before it publishes.
    assert (await get_item(client, org, post["id"]))["status"] == "scheduled"

    clock.advance(30)
    await _assert_posted_once(client, org, rt, instagram, post)
    assert len(instagram.of(PUBLISH)) == 1
    assert len(instagram.of(CREATE)) == 1


async def test_a_post_instagram_made_without_returning_its_id_is_found_not_published_again(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    instagram.respond(PUBLISH, httpx.Response(200, json={}), applied=True)
    await tick(rt)
    assert (await get_item(client, org, post["id"]))["status"] == "scheduled"

    clock.advance(30)
    await _assert_posted_once(client, org, rt, instagram, post)
    assert len(instagram.of(PUBLISH)) == 1


async def test_a_published_post_instagram_does_not_list_yet_is_waited_for_not_published_again(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    instagram.time_out(PUBLISH, applied=True)
    await tick(rt)
    instagram.lists_new_media = False

    _past_timeout(rt, clock)
    for _ in range(3):
        await tick(rt)
        clock.advance(30)

    # The container is `PUBLISHED`, so nothing is published again; the post is not listed, so
    # nothing is concluded yet.
    assert (await get_item(client, org, post["id"]))["status"] in ("publishing", "scheduled")
    assert len(instagram.posts) == 1
    assert len(instagram.of(PUBLISH)) == 1

    instagram.lists_new_media = True
    await _assert_posted_once(client, org, rt, instagram, post)
    assert len(instagram.of(PUBLISH)) == 1
    assert len(instagram.of(CREATE)) == 1


async def test_a_timeout_reading_the_permalink_does_not_publish_again(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    # The post is published and its ID saved; the read of its permalink hangs.
    instagram.time_out(MEDIA, applied=True)
    await tick(rt)
    assert (await get_item(client, org, post["id"]))["status"] == "publishing"
    [attempt] = await attempts(rt, post["id"])
    assert adapter_checkpoint(attempt)["media_id"] == instagram.posts[0]["id"]

    _past_timeout(rt, clock)
    await _assert_posted_once(client, org, rt, instagram, post)
    # Recovery needed only the permalink.
    assert _api_calls(instagram) == [LIMIT, CREATE, STATUS, PUBLISH, MEDIA, MEDIA]


async def test_another_post_on_the_account_is_not_mistaken_for_the_item(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    # Staff posted the same caption by hand, long before the item's first attempt.
    instagram.add_post(post["content"]["text"])
    clock.advance(3600)
    instagram.time_out(PUBLISH, applied=True)
    await tick(rt)
    # … and other things while the item waits for recovery.
    instagram.add_post("Doors open at seven tonight")
    instagram.add_post(post["content"]["text"] + " (updated)")

    _past_timeout(rt, clock)
    for _ in range(3):
        await tick(rt)

    item = await get_item(client, org, post["id"])
    assert item["status"] == "published"
    by_api = [p for p in instagram.posts if p["by_api"]]
    assert len(by_api) == 1
    # The item's own post is the one recorded, not the earlier one with the same caption.
    assert item["published_ref"] == by_api[0]["id"]


async def test_repeated_failures_still_yield_one_post_and_one_container(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    instagram.fail(PUBLISH, "rate_limited", times=3)
    for _ in range(3):
        await tick(rt)
        clock.advance(30)
    assert instagram.posts == []

    await _assert_posted_once(client, org, rt, instagram, post)
    all_attempts = await attempts(rt, post["id"])
    assert len(all_attempts) == 4
    keys = {attempt.idempotency_key for attempt in all_attempts}
    assert keys == {f"{post['id']}:{post['current_version_id']}"}
    # Every attempt carried the first attempt's container forward: one was made.
    assert len({attempt.checkpoint["container_id"] for attempt in all_attempts}) == 1
    assert len(instagram.containers) == 1


async def test_two_workers_recovering_the_same_post_publish_it_once(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    instagram.time_out(PUBLISH, applied=False)
    await tick(rt)
    _past_timeout(rt, clock)
    other = Runtime(
        settings=rt.settings,
        clock=rt.clock,
        sessionmaker=rt.sessionmaker,
        http=rt.http,
        adapters=rt.adapters,
        asset_store_override=rt.asset_store_override,
    )
    await tick(rt)
    await tick(other)
    await _assert_posted_once(client, org, rt, instagram, post)
    assert len(instagram.containers) == 1


async def test_a_published_container_instagram_no_longer_shows_is_not_replaced(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    """Instagram answers "no such object" for a container it cannot show. That must not be
    read as "never published": the post is looked for before a new container is made."""
    instagram.time_out(PUBLISH, applied=True)
    await tick(rt)
    instagram.containers.clear()

    _past_timeout(rt, clock)
    await _assert_posted_once(client, org, rt, instagram, post)
    assert len(instagram.of(CREATE)) == 1
    assert len(instagram.of(PUBLISH)) == 1
    assert _api_calls(instagram)[-2:] == [STATUS, LIST]
