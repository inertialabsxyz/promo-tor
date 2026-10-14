"""Publishing an approved social post to X through the pipeline (FR-11, architecture §11).

X is `FakeX` behind `httpx.MockTransport`, answering with the responses recorded in
`tests/fixtures/x/`. Idempotency is covered in `tests/invariants/test_ev06_x.py`.
"""

from datetime import timedelta
from typing import Any

import httpx
import pytest
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.promokit import FakePromoKit
from tests.fakes.x import CREATE, METRICS, TIMELINE, TOKEN, FakeX, error_response
from tests.helpers import Org, get_item
from tests.scheduling import attempts, audit_actions, tick
from tests.xposting import connect_x, post_due, x_connection, x_settings, x_transport

from promotor.channels import registry
from promotor.channels.base import MemoryCheckpoint, PermanentError, PublishedRef, TransientError
from promotor.channels.x import XAdapter
from promotor.config import Settings
from promotor.runtime import Runtime
from promotor.schemas.enums import ChannelName
from promotor.webhooks import outbound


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


def _adapter(rt: Runtime) -> XAdapter:
    adapter = registry.get_adapter(rt, ChannelName.X)
    assert isinstance(adapter, XAdapter)
    return adapter


def _published_ref(org: Org, ref: str, clock: FakeClock) -> PublishedRef:
    return PublishedRef(
        item_id=org.id, organisation_id=org.id, ref=ref, url=None, published_at=clock.now()
    )


# --- Publish ------------------------------------------------------------------------------------


async def test_an_approved_post_is_published_with_its_id_and_permalink(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    post: dict[str, Any],
    host: FakeHost,
) -> None:
    await tick(rt)

    item = await get_item(client, org, post["id"])
    assert item["status"] == "published"
    [created] = x.posts
    # The platform's post ID and permalink are recorded (FR-11).
    assert item["published_ref"] == created["id"]
    assert item["published_url"] == f"https://x.com/thecentre/status/{created['id']}"
    assert x.sent_texts == [post["content"]["text"]]

    # One call, to the post-creation endpoint, as the connected user, carrying the text only.
    assert x.operations() == [TOKEN, "me", CREATE]
    [create] = x.of(CREATE)
    assert (create.method, create.path) == ("POST", "/2/tweets")
    assert create.headers["authorization"] == f"Bearer {x.issued_tokens[0]}"
    assert create.headers["user-agent"].startswith("promo-tor/")
    assert create.body == {"text": post["content"]["text"]}

    assert "item.published" in await audit_actions(client, org, post["id"])
    await outbound.deliver_due(rt, rt.clock.now())
    [notified] = host.of_type("item.published")
    assert notified["data"]["published_ref"] == item["published_ref"]
    assert notified["data"]["published_url"] == item["published_url"]


async def test_every_variant_publishes_to_x(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, campaign: dict[str, Any]
) -> None:
    await connect_x(client, org, x)
    posts = [
        await post_due(client, org, campaign, variant=variant)
        for variant in ("announce", "mid", "lastcall")
    ]

    await tick(rt)

    assert sorted(x.sent_texts) == sorted(post["content"]["text"] for post in posts)
    refs = {(await get_item(client, org, post["id"]))["published_ref"] for post in posts}
    assert refs == {created["id"] for created in x.posts}


async def test_nothing_is_posted_for_an_unapproved_item(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, campaign: dict[str, Any]
) -> None:
    await connect_x(client, org, x)
    await tick(rt)
    assert x.of(CREATE) == []


# --- Failures -----------------------------------------------------------------------------------


@pytest.mark.parametrize("error", ["rate_limited", "rate_limited_legacy", "service_unavailable"])
async def test_a_rate_limit_or_a_passing_error_is_retried_and_posts_once(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    post: dict[str, Any],
    clock: FakeClock,
    error: str,
) -> None:
    x.fail(CREATE, error)

    await tick(rt)

    # A `TransientError`: back to `scheduled`, the connection untouched.
    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("scheduled", None)
    assert x.posts == []
    connection = await x_connection(rt, org)
    assert connection is not None and connection.status == "connected"
    [attempt] = await attempts(rt, post["id"])
    assert attempt.outcome == "retry"
    assert attempt.error is not None and attempt.error.startswith("x answered ")

    clock.advance(30)
    await tick(rt)
    assert (await get_item(client, org, post["id"]))["status"] == "published"
    assert len(x.posts) == 1
    # The retry asked X for the post before it posted again.
    assert x.operations()[-3:] == [CREATE, TIMELINE, CREATE]


async def test_x_being_unreachable_is_retried(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, post: dict[str, Any]
) -> None:
    x.unreachable = True
    await tick(rt)
    assert (await get_item(client, org, post["id"]))["status"] == "scheduled"

    x.unreachable = False
    await tick(rt)
    assert (await get_item(client, org, post["id"]))["status"] == "published"
    assert len(x.posts) == 1


async def test_a_rate_limit_that_outlasts_the_grace_window_fails_the_item(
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
        clock.advance(rt.settings.publish_grace_seconds // 2)
    await tick(rt)

    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "missed_slot")
    assert x.posts == []


async def test_a_revoked_token_fails_the_item_and_expires_the_connection(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    post: dict[str, Any],
    campaign: dict[str, Any],
) -> None:
    x.revoke_access()

    await tick(rt)

    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "connection_expired")
    assert item["failure_detail"] == "the x connection could not be refreshed; connect it again"
    # The refresh token was tried before the connection was given up (#63).
    assert len(x.of(TOKEN)) == 2
    connection = await x_connection(rt, org)
    assert connection is not None and connection.status == "expired"
    [listed] = (await client.get("/v1/connections", headers=org.headers)).json()["connections"]
    assert listed["status"] == "expired"

    # The next item fails without a call to X: an expired connection is not used (FR-7).
    calls = len(x.calls)
    later = await post_due(client, org, campaign, variant="mid")
    await tick(rt)
    item = await get_item(client, org, later["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "connection_expired")
    assert len(x.calls) == calls
    assert x.posts == []


async def test_a_token_x_refuses_before_its_time_is_refreshed_and_the_post_goes_out(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    """A `401` with a refresh token that still works does not end the connection (#63)."""
    x.end_access_tokens()

    await tick(rt)

    # X did not take the post; the tokens were refreshed, and the attempt is retried.
    assert x.posts == []
    assert len(x.of(TOKEN)) == 2
    connection = await x_connection(rt, org)
    assert connection is not None and connection.status == "connected"
    assert (await get_item(client, org, post["id"]))["status"] == "scheduled"

    clock.advance(30)
    await tick(rt)

    item = await get_item(client, org, post["id"])
    assert item["status"] == "published"
    [created] = x.of(CREATE)[-1:]
    assert created.headers["authorization"] == f"Bearer {x.issued_tokens[-2]}"


async def test_a_post_fails_clearly_when_x_is_not_connected(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, campaign: dict[str, Any]
) -> None:
    post = await post_due(client, org, campaign)
    await tick(rt)
    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "connection_missing")
    assert x.calls == []


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        ("forbidden", "x answered 403 Forbidden: You are not permitted to perform this action."),
        ("client_forbidden", "x answered 403 Client Forbidden: This request must be made"),
        ("invalid_request", "x answered 400 Invalid Request: One or more parameters"),
        # A spending cap is a `429`, but no retry inside the grace window can pass it.
        ("usage_capped", "x answered 429 UsageCapExceeded: Usage cap exceeded"),
    ],
)
async def test_a_refusal_fails_the_item_and_leaves_the_connection(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    post: dict[str, Any],
    error: str,
    detail: str,
) -> None:
    x.fail(CREATE, error)

    await tick(rt)
    await tick(rt)

    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "channel_error")
    assert item["failure_detail"].startswith(detail)
    assert len(x.of(CREATE)) == 1
    connection = await x_connection(rt, org)
    assert connection is not None and connection.status == "connected"


async def test_an_error_that_is_not_a_problem_document_is_still_classified(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, post: dict[str, Any]
) -> None:
    x.respond(CREATE, httpx.Response(502, text="<html>Bad Gateway</html>"))
    await tick(rt)
    [attempt] = await attempts(rt, post["id"])
    assert (attempt.outcome, attempt.error) == ("retry", "x answered 502")


async def test_a_token_that_ran_out_while_the_worker_was_down_is_refreshed_before_the_post(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    campaign: dict[str, Any],
    clock: FakeClock,
) -> None:
    await connect_x(client, org, x)
    clock.advance(timedelta(hours=6))
    post = await post_due(client, org, campaign)

    await tick(rt)

    assert (await get_item(client, org, post["id"]))["status"] == "published"
    assert x.operations() == [TOKEN, "me", TOKEN, CREATE]
    [create] = x.of(CREATE)
    assert create.headers["authorization"] == f"Bearer {x.issued_tokens[2]}"


async def test_an_incomplete_connection_is_reported_not_used(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, post: dict[str, Any]
) -> None:
    from sqlalchemy import update

    from promotor.db.models import Connection

    async with rt.sessionmaker() as session:
        await session.execute(update(Connection).values(settings={}))
        await session.commit()
    await tick(rt)
    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "connection_missing")
    assert x.of(CREATE) == []


# --- Reconcile ----------------------------------------------------------------------------------


async def test_reconcile_asks_nothing_when_nothing_was_ever_sent(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, post: dict[str, Any]
) -> None:
    from tests.scheduling import item_row

    from promotor.publisher import pipeline

    row = await item_row(rt, post["id"])
    assert row.current_version_id is not None
    calls = len(x.calls)

    async with rt.sessionmaker() as session:
        from promotor.db.models import Campaign, ContentVersion, Event

        campaign = await session.get_one(Campaign, row.campaign_id)
        event = await session.get_one(Event, campaign.event_id)
        version = await session.get_one(ContentVersion, row.current_version_id)
        request = pipeline._request(row, campaign, event, version)

    assert await _adapter(rt).reconcile(request, MemoryCheckpoint()) is None
    assert len(x.calls) == calls


# --- Metrics ------------------------------------------------------------------------------------


async def test_fetch_metrics_returns_the_posts_aggregate_public_metrics(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    await tick(rt)
    ref = (await get_item(client, org, post["id"]))["published_ref"]

    sample = await _adapter(rt).fetch_metrics(_published_ref(org, ref, clock))

    assert sample is not None
    assert sample.source == "x"
    assert sample.collected_at == clock.now()
    assert sample.metrics == {
        "impression_count": 5432,
        "like_count": 234,
        "reply_count": 12,
        "retweet_count": 50,
        "quote_count": 5,
        "bookmark_count": 8,
    }
    [call] = x.of(METRICS)
    assert (call.method, call.path) == ("GET", f"/2/tweets/{ref}")
    # Public metrics only: nothing about one reader is asked for (D5).
    assert call.query == {"tweet.fields": "public_metrics"}


async def test_fetch_metrics_keeps_only_whole_number_counts_it_knows(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    await tick(rt)
    ref = (await get_item(client, org, post["id"]))["published_ref"]
    x.metrics = {  # type: ignore[assignment]  # what X must never send, to prove it is dropped
        "repost_count": 7,
        "like_count": 3,
        "impression_count": 1.5,
        "reply_count": True,
        "liked_by": ["someone"],
    }

    sample = await _adapter(rt).fetch_metrics(_published_ref(org, ref, clock))

    assert sample is not None
    assert sample.metrics == {"repost_count": 7, "like_count": 3}


async def test_fetch_metrics_has_nothing_for_a_post_that_is_gone(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    await tick(rt)
    ref = (await get_item(client, org, post["id"]))["published_ref"]
    adapter = _adapter(rt)

    x.deleted.add(ref)
    assert await adapter.fetch_metrics(_published_ref(org, ref, clock)) is None
    x.respond(METRICS, httpx.Response(404, json={"title": "Not Found Error", "status": 404}))
    assert await adapter.fetch_metrics(_published_ref(org, ref, clock)) is None
    # A reference that is not an X post ID is never put in a URL.
    calls = len(x.calls)
    assert await adapter.fetch_metrics(_published_ref(org, "../users/me", clock)) is None
    assert len(x.calls) == calls


async def test_fetch_metrics_reports_a_rate_limit_and_a_revoked_token(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    post: dict[str, Any],
    clock: FakeClock,
) -> None:
    await tick(rt)
    ref = (await get_item(client, org, post["id"]))["published_ref"]
    adapter = _adapter(rt)

    x.respond(METRICS, error_response("rate_limited"))
    with pytest.raises(TransientError):
        await adapter.fetch_metrics(_published_ref(org, ref, clock))

    # An access token X refuses before its time is refreshed; the connection stays (#63).
    x.end_access_tokens()
    with pytest.raises(TransientError):
        await adapter.fetch_metrics(_published_ref(org, ref, clock))
    connection = await x_connection(rt, org)
    assert connection is not None and connection.status == "connected"
    assert await adapter.fetch_metrics(_published_ref(org, ref, clock)) is not None

    x.revoke_access()
    with pytest.raises(PermanentError) as revoked:
        await adapter.fetch_metrics(_published_ref(org, ref, clock))
    assert revoked.value.failure_code == "connection_expired"
    connection = await x_connection(rt, org)
    assert connection is not None and connection.status == "expired"
