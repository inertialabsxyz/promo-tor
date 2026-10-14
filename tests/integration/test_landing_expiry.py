"""Landing page expiry and replacement on cancellation (architecture §12; FR-8, FR-6)."""

from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from tests.conftest import SignedPost
from tests.fakes.asset_store import FakeAssetStore
from tests.fakes.clock import FakeClock
from tests.helpers import Org, approve, find_item, get_item
from tests.hosting import (
    CHANGES,
    hosted_assets,
    hosting_settings,
    install_store,
    page_key,
    publish_landing,
)
from tests.scheduling import audit_actions

from promotor import hashing, worker
from promotor.config import Settings
from promotor.hosting import expiry, landing
from promotor.hosting.store import R2AssetStore
from promotor.publisher import pipeline
from promotor.runtime import Runtime
from promotor.schemas.enums import LandingExpiryAction

EVENT_DATE = datetime.fromisoformat("2026-12-01T19:30:00+01:00")


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return hosting_settings(settings, landing_expiry_days=7)


@pytest.fixture
def store(rt: Runtime) -> FakeAssetStore:
    return install_store(rt)


def _remove(rt: Runtime) -> None:
    rt.settings = rt.settings.model_copy(
        update={"landing_expiry_action": LandingExpiryAction.REMOVE}
    )


def test_a_page_expires_the_configured_number_of_days_after_the_event(settings: Settings) -> None:
    assert expiry.expiry_time(settings, {"eventDate": EVENT_DATE.isoformat()}) == (
        EVENT_DATE + timedelta(days=7)
    )
    assert expiry.expiry_time(settings, {"title": "No date yet"}) is None
    assert expiry.expiry_time(settings, {"eventDate": None}) is None


async def test_a_page_is_replaced_with_an_ended_page_at_the_configured_time_and_not_before(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    store: FakeAssetStore,
) -> None:
    published = await publish_landing(client, org, rt, campaign)
    key = page_key(campaign)
    live = store.objects[key].data

    clock.set(EVENT_DATE + timedelta(days=7) - timedelta(seconds=1))
    await worker.tick(rt, clock.now())
    assert store.objects[key].data == live

    clock.advance(1)
    await worker.tick(rt, clock.now())
    await worker.wait_for_background()
    ended = store.objects[key]
    assert ended.data == landing.render_ended(campaign["event"], "en").encode()
    assert ended.content_type == "text/html; charset=utf-8"
    assert "This event has ended." in store.text(key)
    assert published["content"]["body_html"] not in store.text(key)

    page, replacement = await hosted_assets(rt, "landing"), await hosted_assets(rt, "ended_page")
    assert page[0].removed_at == clock.now()
    assert replacement[0].key == key
    assert replacement[0].public_url == published["published_url"]
    assert replacement[0].sha256 == hashing.sha256_hex(ended.data)
    assert replacement[0].removed_at is None
    assert str(replacement[0].item_id) == published["id"]
    # A published item is never changed automatically: the URL now serves the ended page.
    after = await get_item(client, org, published["id"])
    assert (after["status"], after["published_url"]) == ("published", published["published_url"])
    assert "landing.replaced" in await audit_actions(client, org, published["id"])


async def test_expiry_happens_once(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    store: FakeAssetStore,
) -> None:
    await publish_landing(client, org, rt, campaign)
    clock.set(EVENT_DATE + timedelta(days=8))
    for _ in range(3):
        await expiry.expire_due(rt, clock.now())
        clock.advance(30)
    assert len(store.puts_of(page_key(campaign))) == 2  # the page, then the ended page
    assert len(await hosted_assets(rt, "ended_page")) == 1
    assert store.deletes == []


async def test_a_page_is_removed_instead_when_so_configured(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    store: FakeAssetStore,
) -> None:
    _remove(rt)
    published = await publish_landing(client, org, rt, campaign)
    key = page_key(campaign)
    clock.set(EVENT_DATE + timedelta(days=7))
    await expiry.expire_due(rt, clock.now())
    assert key not in store.objects
    assert store.deletes == [key]
    [page] = await hosted_assets(rt, "landing")
    assert page.removed_at == clock.now()
    assert await hosted_assets(rt, "ended_page") == []
    assert "landing.removed" in await audit_actions(client, org, published["id"])
    # The poster stays: only the landing page expires.
    assert [asset.removed_at for asset in await hosted_assets(rt, "poster_png")] == [None]
    assert len(store.objects) == 1


async def test_a_postponed_event_keeps_its_page_until_the_new_expiry(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    clock: FakeClock,
    store: FakeAssetStore,
    signed_post: SignedPost,
) -> None:
    await publish_landing(client, org, rt, campaign)
    key = page_key(campaign)
    live = store.objects[key].data
    new_date = EVENT_DATE + timedelta(days=30)
    response = await signed_post(
        CHANGES,
        {
            "delivery_id": "d-1",
            "type": "updated",
            "event": {**event, "eventDate": new_date.isoformat()},
        },
    )
    assert response.status_code == 200, response.text

    clock.set(EVENT_DATE + timedelta(days=8))
    await expiry.expire_due(rt, clock.now())
    assert store.objects[key].data == live
    [page] = await hosted_assets(rt, "landing")
    assert page.expires_at == new_date + timedelta(days=7)

    clock.set(new_date + timedelta(days=7))
    await expiry.expire_due(rt, clock.now())
    assert "This event has ended." in store.text(key)


async def test_a_page_whose_event_has_no_date_does_not_expire(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    event: dict[str, Any],
    clock: FakeClock,
    store: FakeAssetStore,
) -> None:
    del event["eventDate"]
    response = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    campaign = response.json()
    await publish_landing(client, org, rt, campaign)
    live = store.objects[page_key(campaign)].data
    clock.advance(timedelta(days=3650))
    await expiry.expire_due(rt, clock.now())
    assert store.objects[page_key(campaign)].data == live
    assert (await hosted_assets(rt, "landing"))[0].expires_at is None


async def test_a_store_failure_at_expiry_is_retried_on_the_next_tick(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    store: FakeAssetStore,
) -> None:
    await publish_landing(client, org, rt, campaign)
    key = page_key(campaign)
    clock.set(EVENT_DATE + timedelta(days=7))
    store.fail(times=1)
    await expiry.expire_due(rt, clock.now())
    assert "This event has ended." not in store.text(key)
    assert (await hosted_assets(rt, "landing"))[0].removed_at is None

    clock.advance(30)
    await expiry.expire_due(rt, clock.now())
    assert "This event has ended." in store.text(key)


async def test_a_page_whose_upload_never_went_through_is_not_replaced(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    store: FakeAssetStore,
) -> None:
    # The page is recorded before it is uploaded. Here the upload fails until the grace window
    # has passed, so the record is of a page that was never public.
    key = page_key(campaign)
    store.refused_keys.add(key)
    approved = await approve(client, org, find_item(campaign, "landing"))
    await pipeline.run_due(rt, clock.now())
    clock.advance(rt.settings.publish_grace_seconds + 1)
    await pipeline.run_due(rt, clock.now())
    failed = await get_item(client, org, approved["id"])
    assert (failed["status"], failed["failure_code"]) == ("failed", "missed_slot")
    assert key not in store.objects
    assert [page.removed_at for page in await hosted_assets(rt, "landing")] == [None]
    store.refused_keys.clear()

    clock.set(EVENT_DATE + timedelta(days=7))
    await expiry.expire_due(rt, clock.now())
    assert key not in store.objects
    assert (await hosted_assets(rt, "landing"))[0].removed_at == clock.now()
    assert await hosted_assets(rt, "ended_page") == []


# --- Cancellation (FR-6) ----------------------------------------------------------------------


async def test_cancelling_the_event_replaces_the_page_with_a_cancelled_page_at_once(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    store: FakeAssetStore,
    signed_post: SignedPost,
) -> None:
    published = await publish_landing(client, org, rt, campaign)
    key = page_key(campaign)
    clock.advance(timedelta(days=1))

    response = await signed_post(CHANGES, {"delivery_id": "d-1", "type": "cancelled"})
    assert response.status_code == 200, response.text

    # No worker tick in between: the page changed inside the cancellation.
    cancelled = store.objects[key]
    assert cancelled.data == landing.render_cancelled(campaign["event"], "en").encode()
    assert "This event has been cancelled." in store.text(key)
    assert published["content"]["body_html"] not in store.text(key)

    [page] = await hosted_assets(rt, "landing")
    assert page.removed_at == clock.now()
    [replacement] = await hosted_assets(rt, "cancelled_page")
    assert replacement.key == key
    assert replacement.sha256 == hashing.sha256_hex(cancelled.data)
    assert replacement.expires_at is None
    after = await get_item(client, org, published["id"])
    assert (after["status"], after["published_url"]) == ("published", published["published_url"])
    assert "landing.replaced" in await audit_actions(client, org, published["id"])

    # The cancelled page is not later swapped for an "event has ended" page.
    clock.set(EVENT_DATE + timedelta(days=30))
    await expiry.expire_due(rt, clock.now())
    assert store.objects[key] == cancelled
    assert await hosted_assets(rt, "ended_page") == []


async def test_cancelling_an_event_with_no_published_page_touches_nothing(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    store: FakeAssetStore,
    signed_post: SignedPost,
) -> None:
    approved = await approve(client, org, find_item(campaign, "landing"))
    response = await signed_post(CHANGES, {"delivery_id": "d-1", "type": "cancelled"})
    assert response.status_code == 200, response.text
    await pipeline.run_due(rt, rt.clock.now())
    await expiry.expire_due(rt, rt.clock.now())
    assert (await get_item(client, org, approved["id"]))["status"] == "cancelled"
    assert store.puts == [] and await hosted_assets(rt) == []


async def test_a_store_failure_does_not_block_the_cancellation_and_the_next_tick_replaces(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    store: FakeAssetStore,
    signed_post: SignedPost,
) -> None:
    await publish_landing(client, org, rt, campaign)
    key = page_key(campaign)
    email = await approve(client, org, find_item(campaign, "email"))

    store.fail(times=1)
    response = await signed_post(CHANGES, {"delivery_id": "d-1", "type": "cancelled"})
    assert response.status_code == 200, response.text
    assert response.json()["event_status"] == "cancelled"
    # Cancellation is final whatever the store does (EV-5).
    assert (await get_item(client, org, email["id"]))["status"] == "cancelled"
    assert "This event has been cancelled." not in store.text(key)

    clock.advance(30)
    await worker.tick(rt, clock.now())
    await worker.wait_for_background()
    assert "This event has been cancelled." in store.text(key)
    assert len(await hosted_assets(rt, "cancelled_page")) == 1


async def test_a_misconfigured_store_does_not_block_the_cancellation(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    store: FakeAssetStore,
    signed_post: SignedPost,
) -> None:
    await publish_landing(client, org, rt, campaign)
    key = page_key(campaign)
    email = await approve(client, org, find_item(campaign, "email"))

    # The real store, with an endpoint the S3 client refuses before it makes any call.
    rt.asset_store_override = R2AssetStore(
        rt.settings.model_copy(
            update={
                "asset_store_endpoint": "acct.r2.example.com",
                "asset_store_bucket": "promo",
                "asset_store_access_key": SecretStr("made-up-access-key"),
                "asset_store_secret_key": SecretStr("made-up-secret-key"),
            }
        )
    )
    response = await signed_post(CHANGES, {"delivery_id": "d-1", "type": "cancelled"})
    assert response.status_code == 200, response.text
    assert response.json()["event_status"] == "cancelled"
    assert (await get_item(client, org, email["id"]))["status"] == "cancelled"

    # Once the setting is put right, the next tick replaces the page.
    rt.asset_store_override = store
    await expiry.expire_due(rt, clock.now())
    assert "This event has been cancelled." in store.text(key)


class _CancelledDuringUpload(FakeAssetStore):
    """A store whose first upload of a page is overtaken by the event's cancellation: the host's
    notification arrives after the page was recorded and before the upload has landed."""

    def __init__(self, signed_post: SignedPost) -> None:
        super().__init__()
        self.signed_post = signed_post
        self.cancellation: httpx.Response | None = None

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        if key.startswith("events/") and self.cancellation is None:
            self.cancellation = await self.signed_post(
                CHANGES, {"delivery_id": "d-1", "type": "cancelled"}
            )
        await super().put(key, data, content_type)


async def test_a_page_whose_upload_lands_during_the_cancellation_is_still_replaced(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    signed_post: SignedPost,
) -> None:
    store = _CancelledDuringUpload(signed_post)
    rt.asset_store_override = store
    key = page_key(campaign)
    item = await publish_landing(client, org, rt, campaign)
    assert store.cancellation is not None and store.cancellation.status_code == 200
    # The cancellation found a recorded page with nothing uploaded yet; the upload then landed.
    assert key in store.objects
    assert "This event has been cancelled." not in store.text(key)
    # The page is public, so its record must still say so (architecture §12) ...
    assert [page.removed_at for page in await hosted_assets(rt, "landing")] == [None]

    # ... and the next tick replaces it (FR-6).
    clock.advance(30)
    await expiry.expire_due(rt, clock.now())
    assert "This event has been cancelled." in store.text(key)
    assert item["content"]["body_html"] not in store.text(key)
    assert len(await hosted_assets(rt, "cancelled_page")) == 1
    assert [page.removed_at for page in await hosted_assets(rt, "landing")] == [clock.now()]


async def test_a_recorded_page_whose_upload_failed_is_retired_once_its_item_is_settled(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    store: FakeAssetStore,
    signed_post: SignedPost,
) -> None:
    # The upload fails, so the item is back to `scheduled` with its page recorded. Cancelling
    # the event cancels the item: no upload can follow, and the record is retired at once.
    key = page_key(campaign)
    store.refused_keys.add(key)
    approved = await approve(client, org, find_item(campaign, "landing"))
    await pipeline.run_due(rt, clock.now())
    assert (await get_item(client, org, approved["id"]))["status"] == "scheduled"
    assert [page.removed_at for page in await hosted_assets(rt, "landing")] == [None]

    response = await signed_post(CHANGES, {"delivery_id": "d-1", "type": "cancelled"})
    assert response.status_code == 200, response.text
    assert (await get_item(client, org, approved["id"]))["status"] == "cancelled"
    assert [page.removed_at for page in await hosted_assets(rt, "landing")] == [clock.now()]
    assert key not in store.objects and await hosted_assets(rt, "cancelled_page") == []


async def test_a_cancelled_page_is_removed_at_expiry_when_pages_are_removed(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    store: FakeAssetStore,
    signed_post: SignedPost,
) -> None:
    _remove(rt)
    await publish_landing(client, org, rt, campaign)
    key = page_key(campaign)
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "cancelled"})
    [replacement] = await hosted_assets(rt, "cancelled_page")
    assert replacement.expires_at == EVENT_DATE + timedelta(days=7)

    clock.set(EVENT_DATE + timedelta(days=7) - timedelta(seconds=1))
    await expiry.expire_due(rt, clock.now())
    assert "This event has been cancelled." in store.text(key)

    clock.advance(1)
    await expiry.expire_due(rt, clock.now())
    assert key not in store.objects
    assert (await hosted_assets(rt, "cancelled_page"))[0].removed_at == clock.now()


async def test_an_expired_page_is_left_alone_by_a_late_cancellation(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    store: FakeAssetStore,
    signed_post: SignedPost,
) -> None:
    await publish_landing(client, org, rt, campaign)
    clock.set(EVENT_DATE + timedelta(days=7))
    await expiry.expire_due(rt, clock.now())
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "cancelled"})
    await expiry.expire_due(rt, clock.now())
    assert "This event has ended." in store.text(page_key(campaign))
    assert await hosted_assets(rt, "cancelled_page") == []
