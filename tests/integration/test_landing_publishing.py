"""A landing page through the real pipeline and the real landing adapter, with the in-memory
asset store (architecture §11, §12; FR-8, FR-9)."""

import json
import re
import uuid
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from tests.fakes.asset_store import FakeAssetStore
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.helpers import Org, approve, find_item, get_item
from tests.hosting import (
    hosted_assets,
    hosting_settings,
    install_store,
    landing_request,
    page_key,
    publish_landing,
)
from tests.scheduling import attempts

from promotor import hashing, worker
from promotor.channels.base import MemoryCheckpoint, PublishedRef
from promotor.channels.landing import LandingAdapter
from promotor.config import Settings
from promotor.hosting import poster
from promotor.hosting.store import AssetStoreNotConfigured, R2AssetStore
from promotor.publisher import pipeline
from promotor.runtime import Runtime


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return hosting_settings(settings)


@pytest.fixture
def store(rt: Runtime) -> FakeAssetStore:
    return install_store(rt)


async def test_a_worker_tick_publishes_an_approved_landing_page_to_a_public_url(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    store: FakeAssetStore,
    host: FakeHost,
) -> None:
    approved = await approve(client, org, find_item(campaign, "landing"))
    assert (approved["status"], approved["slot_source"]) == ("scheduled", "on_approval")
    assert store.puts == []

    await worker.tick(rt, clock.now())
    await worker.wait_for_background()

    published = await get_item(client, org, approved["id"])
    key = page_key(campaign)
    assert key == f"events/midsummer-jazz-night-{campaign['id'][:8]}/index.html"
    assert published["status"] == "published"
    assert published["published_ref"] == key
    assert published["published_url"] == f"https://assets.test/{key}"

    html = store.text(key)
    [json_ld] = re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    assert json.loads(json_ld) == published["content"]["json_ld"]
    assert json.loads(json_ld)["@type"] == "Event"
    assert f"<title>{published['content']['meta_title']}</title>" in html
    assert published["content"]["body_html"] in html
    poster_url = f"https://assets.test/posters/{published['content']['poster_sha256']}.png"
    assert f'src="{poster_url}"' in html

    clock.advance(timedelta(seconds=rt.settings.worker_tick_seconds))
    await worker.tick(rt, clock.now())
    await worker.wait_for_background()
    [notification] = host.of_type("item.published")
    assert notification["data"]["published_url"] == published["published_url"]
    # A second tick uploads nothing more.
    assert len(store.puts_of(key)) == 1


async def test_the_page_and_the_poster_are_recorded_as_hosted_assets(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    store: FakeAssetStore,
) -> None:
    published = await publish_landing(client, org, rt, campaign)
    sha256 = published["content"]["poster_sha256"]
    by_kind = {asset.kind: asset for asset in await hosted_assets(rt)}
    assert set(by_kind) == {"landing", "poster_png"}

    page = by_kind["landing"]
    assert str(page.item_id) == published["id"]
    assert str(page.campaign_id) == campaign["id"]
    assert page.key == page_key(campaign)
    assert page.sha256 == hashing.sha256_hex(store.objects[page.key].data)
    assert page.removed_at is None
    # 30 days after the event, which starts at 19:30 at +01:00.
    assert page.expires_at == datetime.fromisoformat("2026-12-31T19:30:00+01:00")

    png = by_kind["poster_png"]
    assert str(png.item_id) == find_item(campaign, "poster")["id"]
    assert png.key == poster.png_key(sha256)
    assert png.sha256 == sha256
    assert png.public_url == store.public_url(png.key)
    assert png.expires_at is None


async def test_a_campaign_without_a_poster_publishes_a_page_without_one(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    event: dict[str, Any],
    store: FakeAssetStore,
    promokit: Any,
) -> None:
    promokit.asset_errors["poster"] = "the poster could not be generated"
    response = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    campaign = response.json()
    published = await publish_landing(client, org, rt, campaign)
    assert published["status"] == "published"
    assert published["content"]["poster_sha256"] is None
    assert [put.key for put in store.puts] == [page_key(campaign)]
    assert "<img" not in store.text(page_key(campaign))


async def test_a_store_that_is_down_is_retried_on_the_next_tick(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    store: FakeAssetStore,
) -> None:
    store.fail(times=1)
    item = await publish_landing(client, org, rt, campaign)
    assert item["status"] == "scheduled"
    assert store.puts == []

    clock.advance(30)
    await pipeline.run_due(rt, clock.now())
    published = await get_item(client, org, item["id"])
    assert published["status"] == "published"
    assert len(store.puts_of(page_key(campaign))) == 1
    assert [attempt.outcome for attempt in await attempts(rt, item["id"])] == [
        "retry",
        "published",
    ]
    assert len(await hosted_assets(rt, "landing")) == 1


async def test_a_store_that_is_down_when_asked_about_a_retry_is_asked_again(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    store: FakeAssetStore,
) -> None:
    # Down for the first attempt, and still down when the second asks whether the page is
    # already there: the item goes back to `scheduled` both times, and is not left `publishing`.
    store.fail(times=2)
    item = await publish_landing(client, org, rt, campaign)
    for _ in range(2):
        assert (await get_item(client, org, item["id"]))["status"] == "scheduled"
        clock.advance(30)
        await pipeline.run_due(rt, clock.now())
    assert (await get_item(client, org, item["id"]))["status"] == "published"
    assert len(store.puts_of(page_key(campaign))) == 1


async def test_a_page_uploaded_before_a_crash_is_found_there_and_not_uploaded_again(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    store: FakeAssetStore,
) -> None:
    # The store takes the poster, then takes the page — and the answer never arrives.
    key = page_key(campaign)

    class Crash(BaseException):
        pass

    approved = await approve(client, org, find_item(campaign, "landing"))
    original_put = store.put

    async def put(put_key: str, data: bytes, content_type: str) -> None:
        if put_key == key:
            store.lose_response = Crash()
        await original_put(put_key, data, content_type)

    store.put = put  # type: ignore[method-assign]
    with pytest.raises(Crash):
        await pipeline.publish_item(rt, uuid.UUID(approved["id"]), clock.now())
    store.put = original_put  # type: ignore[method-assign]
    assert (await get_item(client, org, approved["id"]))["status"] == "publishing"

    clock.advance(rt.settings.publishing_timeout_seconds + 1)
    await pipeline.run_due(rt, clock.now())
    published = await get_item(client, org, approved["id"])
    assert published["status"] == "published"
    assert published["published_url"] == store.public_url(key)
    # Recovery asked the store and found the page there, with the bytes it expected.
    assert len(store.puts_of(key)) == 1
    [page] = await hosted_assets(rt, "landing")
    assert page.sha256 == hashing.sha256_hex(store.objects[key].data)


async def test_reconcile_does_not_take_another_page_at_the_key_for_this_one(
    org: Org, rt: Runtime, campaign: dict[str, Any], store: FakeAssetStore
) -> None:
    adapter = LandingAdapter(rt)
    request = landing_request(org, campaign, find_item(campaign, "landing"))
    assert await adapter.reconcile(request, MemoryCheckpoint()) is None

    await store.put(page_key(campaign), b"<p>an earlier draft</p>", "text/html")
    assert await adapter.reconcile(request, MemoryCheckpoint()) is None
    assert await hosted_assets(rt) == []

    result = await adapter.publish(request, MemoryCheckpoint())
    assert await adapter.reconcile(request, MemoryCheckpoint()) == result
    # However often the page is uploaded or asked about, it is recorded once.
    assert await adapter.publish(request, MemoryCheckpoint()) == result
    assert len(await hosted_assets(rt, "landing")) == 1


async def test_every_attempt_uses_the_key_the_first_attempt_chose(
    org: Org, rt: Runtime, campaign: dict[str, Any], store: FakeAssetStore
) -> None:
    adapter = LandingAdapter(rt)
    item = find_item(campaign, "landing")
    checkpoint = MemoryCheckpoint()
    first = await adapter.publish(landing_request(org, campaign, item), checkpoint)
    assert checkpoint.data == {"key": first.ref}

    renamed = {**campaign, "event": {**campaign["event"], "title": "A new name"}}
    again = await adapter.publish(landing_request(org, renamed, item), checkpoint)
    assert again == first
    assert list(store.objects) == [f"posters/{item['content']['poster_sha256']}.png", first.ref]


async def test_the_landing_channel_has_no_metrics(rt: Runtime) -> None:
    published = PublishedRef(
        item_id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        ref="events/a/index.html",
        url="https://assets.test/events/a/index.html",
        published_at=rt.clock.now(),
    )
    assert await LandingAdapter(rt).fetch_metrics(published) is None


async def test_an_unconfigured_store_fails_the_item_instead_of_dropping_it(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    # No store injected and no hosting settings: the real store, with nothing to connect to.
    rt.asset_store_override = R2AssetStore(
        rt.settings.model_copy(update={"asset_public_base_url": None})
    )
    item = await publish_landing(client, org, rt, campaign)
    assert (item["status"], item["failure_code"]) == ("failed", "channel_error")
    assert "is not set" in item["failure_detail"]
    with pytest.raises(AssetStoreNotConfigured):
        rt.asset_store.public_url("a")
