"""Publishing an approved social post to Instagram through the pipeline (FR-11, architecture §11).

Instagram is `FakeInstagram` behind `httpx.MockTransport`, answering with the responses recorded
in `tests/fixtures/instagram/`; the asset store is the in-memory one. Idempotency is covered in
`tests/invariants/test_ev06_instagram.py`.
"""

from datetime import timedelta
from typing import Any

import httpx
import pytest
from tests.fakes.asset_store import FakeAssetStore
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.instagram import (
    CREATE,
    EXCHANGE,
    INSIGHTS,
    LIMIT,
    LIST,
    ME,
    MEDIA,
    PUBLISH,
    STATUS,
    TOKEN,
    FakeInstagram,
)
from tests.fakes.promokit import FakePromoKit
from tests.helpers import Org, get_item
from tests.instagramming import (
    IG_ID,
    connect_instagram,
    instagram_connection,
    instagram_settings,
    instagram_transport,
    install_instagram_store,
    post_due,
)
from tests.scheduling import adapter_checkpoint, attempts, audit_actions, tick

from promotor.channels import instagram as channel
from promotor.channels import registry
from promotor.channels.base import PermanentError, PublishedRef, TransientError
from promotor.channels.instagram import InstagramAdapter
from promotor.config import Settings
from promotor.hosting import poster
from promotor.runtime import Runtime
from promotor.schemas.enums import ChannelName
from promotor.webhooks import outbound

CONNECT = [TOKEN, EXCHANGE, ME]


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
    """The adapter waits between two reads of a container's status. Tests do not."""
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


def _adapter(rt: Runtime) -> InstagramAdapter:
    adapter = registry.get_adapter(rt, ChannelName.INSTAGRAM)
    assert isinstance(adapter, InstagramAdapter)
    return adapter


def _published_ref(org: Org, ref: str, clock: FakeClock) -> PublishedRef:
    return PublishedRef(
        item_id=org.id, organisation_id=org.id, ref=ref, url=None, published_at=clock.now()
    )


def _api_calls(instagram: FakeInstagram) -> list[str]:
    """The calls made to publish, without the three that connected the account."""
    return instagram.operations()[len(CONNECT) :]


# --- Publish ------------------------------------------------------------------------------------


async def test_an_approved_post_is_published_with_its_id_and_permalink(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    store: FakeAssetStore,
    post: dict[str, Any],
    host: FakeHost,
) -> None:
    await tick(rt)

    item = await get_item(client, org, post["id"])
    assert item["status"] == "published"
    [published] = instagram.posts
    # The platform's post ID and permalink are recorded (FR-11).
    assert item["published_ref"] == published["id"]
    assert item["published_url"] == published["permalink"]
    assert published["caption"] == post["content"]["text"]

    # The limit, the container, its status, the publish, the permalink — as the connected
    # account, with the token in a header.
    assert instagram.operations() == [*CONNECT, LIMIT, CREATE, STATUS, PUBLISH, MEDIA]
    [create] = instagram.of(CREATE)
    key = poster.jpeg_key(post["content"]["poster_sha256"])
    assert (create.method, create.host) == ("POST", "graph.instagram.com")
    assert create.path == f"/v25.0/{IG_ID}/media"
    assert create.headers["authorization"] == f"Bearer {instagram.issued_tokens[-1]}"
    assert create.headers["user-agent"].startswith("promo-tor/")
    assert create.body == {
        "image_url": f"https://assets.test/{key}",
        "caption": post["content"]["text"],
    }
    # The image Instagram downloaded is the JPEG in the public store (FR-9, D6).
    assert published["image"] == store.objects[key].data
    assert store.objects[key].content_type == "image/jpeg"
    [container] = instagram.containers.values()
    [publish] = instagram.of(PUBLISH)
    assert publish.path == f"/v25.0/{IG_ID}/media_publish"
    assert publish.body == {"creation_id": container["id"]}

    [attempt] = await attempts(rt, post["id"])
    checkpoint = adapter_checkpoint(attempt)
    assert checkpoint["container_id"] == container["id"]
    assert checkpoint["media_id"] == published["id"]

    assert "item.published" in await audit_actions(client, org, post["id"])
    await outbound.deliver_due(rt, rt.clock.now())
    [notified] = host.of_type("item.published")
    assert notified["data"]["published_ref"] == item["published_ref"]
    assert notified["data"]["published_url"] == item["published_url"]


async def test_every_variant_publishes_to_instagram(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    store: FakeAssetStore,
    campaign: dict[str, Any],
) -> None:
    await connect_instagram(client, org, instagram)
    posts = [
        await post_due(client, org, campaign, variant=variant)
        for variant in ("announce", "mid", "lastcall")
    ]

    await tick(rt)

    assert sorted(p["caption"] for p in instagram.posts) == sorted(
        p["content"]["text"] for p in posts
    )
    refs = {(await get_item(client, org, p["id"]))["published_ref"] for p in posts}
    assert refs == {p["id"] for p in instagram.posts}
    # The three posts share one poster: its JPEG is produced and uploaded once.
    assert len(store.puts) == 1


async def test_nothing_is_published_for_an_unapproved_item(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    store: FakeAssetStore,
    campaign: dict[str, Any],
) -> None:
    await connect_instagram(client, org, instagram)
    await tick(rt)
    assert _api_calls(instagram) == []
    assert store.puts == []


async def test_a_container_that_is_still_being_prepared_is_waited_for(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
) -> None:
    instagram.preparation_polls = 3

    await tick(rt)

    assert (await get_item(client, org, post["id"]))["status"] == "published"
    assert _api_calls(instagram) == [LIMIT, CREATE, STATUS, STATUS, STATUS, STATUS, PUBLISH, MEDIA]
    assert len(instagram.posts) == 1


async def test_a_container_that_takes_long_is_resumed_on_the_next_tick_not_made_again(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    instagram.preparation_polls = channel.STATUS_POLLS + 1

    await tick(rt)

    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("scheduled", None)
    assert instagram.posts == []

    clock.advance(30)
    await tick(rt)

    assert (await get_item(client, org, post["id"]))["status"] == "published"
    # One container: the second attempt continued from the one in the checkpoint.
    assert len(instagram.of(CREATE)) == 1
    assert len(instagram.containers) == 1
    assert len(instagram.posts) == 1


async def test_the_permalink_not_being_readable_does_not_fail_a_published_post(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
) -> None:
    instagram.fail(MEDIA, "service_unavailable")

    await tick(rt)
    await tick(rt)

    item = await get_item(client, org, post["id"])
    assert item["status"] == "published"
    [published] = instagram.posts
    assert (item["published_ref"], item["published_url"]) == (published["id"], None)
    assert len(instagram.of(PUBLISH)) == 1


# --- Failures -----------------------------------------------------------------------------------


async def test_an_account_at_its_publishing_limit_is_retried_and_makes_no_container(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    """Over the publishing limit is a passing error (FR-11): the item waits, and publishes when
    the 24-hour window has room again."""
    instagram.quota_total = 2
    first = instagram._post("earlier post 1", image_url=None, by_api=True)
    first["created_at"] = clock.now() - timedelta(hours=23, minutes=30)
    instagram._post("earlier post 2", image_url=None, by_api=True)

    await tick(rt)

    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("scheduled", None)
    assert _api_calls(instagram) == [LIMIT]
    assert instagram.containers == {}
    [attempt] = await attempts(rt, post["id"])
    assert "publishing limit (2 of 2 posts in 24 hours)" in (attempt.error or "")

    # Half an hour on, the first of the two posts is more than 24 hours old.
    clock.advance(timedelta(minutes=31))
    await tick(rt)

    assert (await get_item(client, org, post["id"]))["status"] == "published"
    assert len(instagram.posts) == 3


@pytest.mark.parametrize(
    "error", ["publishing_limit", "rate_limited", "user_rate_limited", "too_many_requests"]
)
async def test_a_limit_instagram_reports_at_the_publish_call_is_retried_and_posts_once(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
    error: str,
) -> None:
    instagram.fail(PUBLISH, error)

    await tick(rt)

    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("scheduled", None)
    assert instagram.posts == []
    connection = await instagram_connection(rt, org)
    assert connection is not None and connection.status == "connected"

    clock.advance(30)
    await tick(rt)

    assert (await get_item(client, org, post["id"]))["status"] == "published"
    assert len(instagram.posts) == 1
    # The retry published the container the first attempt made.
    assert len(instagram.of(CREATE)) == 1


@pytest.mark.parametrize("operation", [LIMIT, CREATE, STATUS, PUBLISH])
async def test_a_passing_error_at_any_step_is_retried_and_posts_once(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
    operation: str,
) -> None:
    instagram.fail(operation, "service_unavailable")

    await tick(rt)
    assert (await get_item(client, org, post["id"]))["status"] == "scheduled"

    clock.advance(30)
    await tick(rt)

    assert (await get_item(client, org, post["id"]))["status"] == "published"
    assert len(instagram.posts) == 1


async def test_instagram_being_unreachable_is_retried(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    instagram.unreachable = True
    await tick(rt)
    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("scheduled", None)

    instagram.unreachable = False
    clock.advance(30)
    await tick(rt)
    assert (await get_item(client, org, post["id"]))["status"] == "published"


async def test_the_asset_store_being_down_is_retried_and_makes_no_container(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    store: FakeAssetStore,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    store.fail(1)

    await tick(rt)

    assert (await get_item(client, org, post["id"]))["status"] == "scheduled"
    assert instagram.containers == {}

    clock.advance(30)
    await tick(rt)
    assert (await get_item(client, org, post["id"]))["status"] == "published"


async def test_a_revoked_token_fails_the_item_and_expires_the_connection(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    host: FakeHost,
) -> None:
    instagram.revoke_access()

    await tick(rt)

    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "connection_expired")
    assert "connect Instagram again" in item["failure_detail"]
    assert instagram.containers == {} and instagram.posts == []
    connection = await instagram_connection(rt, org)
    assert connection is not None and connection.status == "expired"
    [listed] = (await client.get("/v1/connections", headers=org.headers)).json()["connections"]
    assert listed["status"] == "expired"
    audit = await client.get("/v1/audit", headers=org.headers)
    assert "connection.expired" in [entry["action"] for entry in audit.json()["entries"]]
    await outbound.deliver_due(rt, rt.clock.now())
    [notified] = host.of_type("item.failed")
    assert notified["data"]["failure_code"] == "connection_expired"

    # The next item does not reach Instagram at all.
    calls = len(instagram.calls)
    await tick(rt)
    assert len(instagram.calls) == calls


async def test_a_token_that_reached_its_end_fails_the_item_with_connection_expired(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    store: FakeAssetStore,
    campaign: dict[str, Any],
    clock: FakeClock,
) -> None:
    """Nothing refreshed the token for 60 days (the worker was down). Instagram refuses to
    refresh an expired token, so the item fails with a clear status (FR-7)."""
    await connect_instagram(client, org, instagram)
    clock.advance(timedelta(days=61))
    post = await post_due(client, org, campaign)

    await tick(rt)

    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "connection_expired")
    connection = await instagram_connection(rt, org)
    assert connection is not None and connection.status == "expired"
    assert instagram.containers == {}


async def test_an_item_with_no_connection_fails_with_connection_missing(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    store: FakeAssetStore,
    campaign: dict[str, Any],
) -> None:
    post = await post_due(client, org, campaign)
    await tick(rt)
    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "connection_missing")
    assert instagram.calls == []


@pytest.mark.parametrize("error", ["permission_denied", "aspect_ratio", "image_fetch_failed"])
async def test_a_refusal_fails_the_item_and_leaves_the_connection_connected(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    error: str,
) -> None:
    instagram.fail(CREATE, error)

    await tick(rt)

    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "channel_error")
    assert item["failure_detail"].startswith("instagram answered ")
    connection = await instagram_connection(rt, org)
    assert connection is not None and connection.status == "connected"
    assert instagram.posts == []


async def test_an_image_instagram_cannot_process_fails_the_item(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
) -> None:
    # Instagram cannot download the image: its container ends in `ERROR`.
    instagram.fetch = lambda url: None

    await tick(rt)

    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "channel_error")
    assert "could not process the image" in item["failure_detail"]
    assert "could not be fetched" in item["failure_detail"]
    assert instagram.of(PUBLISH) == []
    # The failed container is forgotten: a rescheduled item starts from a new one.
    [attempt] = await attempts(rt, post["id"])
    assert adapter_checkpoint(attempt)["container_id"] is None


async def test_a_container_that_expired_is_replaced(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    """A container lives for 24 hours. One that was never published is replaced, not published
    late and not left to block the item."""
    rt.settings = rt.settings.model_copy(update={"publish_grace_seconds": 3 * 24 * 3600})
    instagram.fail(PUBLISH, "service_unavailable")
    await tick(rt)
    clock.advance(timedelta(hours=25))

    await tick(rt)
    assert (await get_item(client, org, post["id"]))["status"] == "scheduled"
    clock.advance(30)
    await tick(rt)

    assert (await get_item(client, org, post["id"]))["status"] == "published"
    assert len(instagram.containers) == 2
    assert len(instagram.posts) == 1


# --- The adapter, called directly ---------------------------------------------------------------


async def test_reconcile_without_a_checkpoint_asks_instagram_nothing(
    rt: Runtime, org: Org, instagram: FakeInstagram
) -> None:
    from promotor.channels.base import MemoryCheckpoint

    assert await _adapter(rt).reconcile(None, MemoryCheckpoint()) is None  # type: ignore[arg-type]
    assert instagram.calls == []


async def test_errors_are_classified(
    client: httpx.AsyncClient, org: Org, rt: Runtime, instagram: FakeInstagram
) -> None:
    await connect_instagram(client, org, instagram)
    adapter = _adapter(rt)
    token = instagram.issued_tokens[-1]

    for error in ("rate_limited", "publishing_limit", "media_not_ready", "service_unavailable"):
        instagram.fail(LIST, error)
        with pytest.raises(TransientError):
            await adapter._call(org.id, token, "GET", f"/{IG_ID}/media", params=_LIST_PARAMS)
    instagram.fail(LIST, "permission_denied")
    with pytest.raises(PermanentError) as refused:
        await adapter._call(org.id, token, "GET", f"/{IG_ID}/media", params=_LIST_PARAMS)
    assert refused.value.failure_code == "channel_error"
    assert "code 10" in str(refused.value)
    connection = await instagram_connection(rt, org)
    assert connection is not None and connection.status == "connected"

    instagram.fail(LIST, "token_invalid")
    with pytest.raises(PermanentError) as rejected:
        await adapter._call(org.id, token, "GET", f"/{IG_ID}/media", params=_LIST_PARAMS)
    assert rejected.value.failure_code == "connection_expired"
    connection = await instagram_connection(rt, org)
    assert connection is not None and connection.status == "expired"


_LIST_PARAMS = {"fields": "id,caption,permalink,timestamp"}


# --- Metrics ------------------------------------------------------------------------------------


async def test_fetch_metrics_returns_aggregate_insights_for_a_published_post(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    await tick(rt)
    [published] = instagram.posts

    sample = await _adapter(rt).fetch_metrics(_published_ref(org, published["id"], clock))

    assert sample is not None
    assert sample.source == "instagram"
    assert sample.collected_at == clock.now()
    assert sample.metrics == {
        "views": 1840, "reach": 1203, "likes": 150, "comments": 12, "shares": 9, "saved": 21,
        "total_interactions": 192,
    }  # fmt: skip
    # Whole-post totals only: integers, and nothing about one viewer (D5, EV-10).
    assert all(type(value) is int for value in sample.metrics.values())
    [insights] = instagram.of(INSIGHTS)
    assert insights.path == f"/v25.0/{published['id']}/insights"
    assert insights.query == {
        "metric": "views,reach,likes,comments,shares,saved,total_interactions"
    }


async def test_fetch_metrics_is_none_until_instagram_has_insights_or_when_the_post_is_gone(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    await tick(rt)
    [published] = instagram.posts
    ref = _published_ref(org, published["id"], clock)
    adapter = _adapter(rt)

    instagram.insights_ready = False
    assert await adapter.fetch_metrics(ref) is None

    instagram.insights_ready = True
    instagram.deleted.add(published["id"])
    assert await adapter.fetch_metrics(ref) is None

    # A reference that is not an Instagram media ID asks nothing.
    calls = len(instagram.calls)
    assert await adapter.fetch_metrics(_published_ref(org, "not-a-media-id", clock)) is None
    assert len(instagram.calls) == calls


async def test_fetch_metrics_drops_anything_that_is_not_a_requested_count(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    await tick(rt)
    [published] = instagram.posts
    instagram.respond(
        INSIGHTS,
        httpx.Response(
            200,
            json={
                "data": [
                    {"name": "likes", "values": [{"value": 7}]},
                    {"name": "reach", "values": [{"value": "many"}]},
                    {"name": "comments", "values": [{"value": True}]},
                    {"name": "viewer_usernames", "values": [{"value": 3}]},
                    {"name": "shares", "values": []},
                    "noise",
                ]
            },
        ),
    )

    sample = await _adapter(rt).fetch_metrics(_published_ref(org, published["id"], clock))

    assert sample is not None and sample.metrics == {"likes": 7}


async def test_fetch_metrics_with_a_rejected_token_expires_the_connection(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    await tick(rt)
    [published] = instagram.posts
    instagram.revoke_access()

    with pytest.raises(PermanentError) as rejected:
        await _adapter(rt).fetch_metrics(_published_ref(org, published["id"], clock))

    assert rejected.value.failure_code == "connection_expired"
    connection = await instagram_connection(rt, org)
    assert connection is not None and connection.status == "expired"
    # A lookup that needs no listing was made.
    assert instagram.of(LIST) == []
