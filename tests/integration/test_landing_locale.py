"""The language of the public pages (architecture §5, §12; FR-8; inertialabsxyz/promo-tor#58).

The fixed text of a landing page, and the "ended" and "cancelled" pages, are in the language of
the organisation. The landing content carries it as `locale`, so the approved hash covers it.
"""

from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from tests.conftest import SignedPost
from tests.fakes.asset_store import FakeAssetStore
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.helpers import Org, find_item, get_item, make_org, set_locale
from tests.hosting import CHANGES, edit, hosting_settings, install_store, page_key, publish_landing

from promotor import worker
from promotor.config import Settings
from promotor.hosting import landing
from promotor.runtime import Runtime
from promotor.schemas.enums import Locale

EVENT_DATE = "2026-12-01T19:30:00+01:00"


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return hosting_settings(settings, landing_expiry_days=7)


@pytest.fixture
def store(rt: Runtime) -> FakeAssetStore:
    return install_store(rt)


@pytest.fixture
async def org(rt: Runtime, host: FakeHost) -> Org:
    """A Spanish organisation, set before its campaign is made."""
    org = await make_org(rt)
    host.secret = org.host_secret
    await set_locale(rt, org, Locale.ES)
    return org


async def test_new_landing_content_has_the_language_of_the_organisation(
    campaign: dict[str, Any],
) -> None:
    content = find_item(campaign, "landing")["content"]
    assert (content["template_version"], content["locale"]) == ("3", "es")


async def test_the_published_page_of_a_spanish_organisation_has_no_english_text(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    store: FakeAssetStore,
) -> None:
    published = await publish_landing(client, org, rt, campaign)
    page = store.text(page_key(campaign))
    assert page.startswith('<!doctype html>\n<html lang="es">')
    assert f'<time datetime="{EVENT_DATE}">martes, 1 de diciembre de 2026, 19:30</time>' in page
    assert '<a href="https://host.test/tickets/evt-1001">Comprar entradas</a>' in page
    assert "Get tickets" not in page and "December" not in page
    assert page == landing.render_landing(
        published["content"], poster_url=page[page.index('src="') + 5 : page.index('" alt=')]
    )


async def test_a_change_of_language_applies_to_new_content_only(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    item = find_item(campaign, "landing")
    await set_locale(rt, org, Locale.EN)

    # An edit keeps the language of the content that staff saw.
    edited = await edit(client, org, item, meta_title="Noche de jazz")
    assert edited.status_code == 200, edited.text
    assert edited.json()["content"]["locale"] == "es"

    # Regenerated content is new content: it gets the language that the organisation has now.
    response = await client.post(
        f"/v1/campaigns/{campaign['id']}/assets/landing/regenerate", headers=org.headers
    )
    assert response.status_code == 200, response.text
    assert find_item(response.json(), "landing")["content"]["locale"] == "en"


async def test_the_caller_cannot_set_the_language(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    item = find_item(campaign, "landing")
    response = await edit(client, org, item, locale="en")
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_content"
    assert (await get_item(client, org, item["id"]))["content"]["locale"] == "es"


async def test_a_fact_change_keeps_the_language(
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: SignedPost,
) -> None:
    item = find_item(campaign, "landing")
    response = await signed_post(
        CHANGES, {"delivery_id": "d-1", "type": "updated", "event": {**event, "price": "€15"}}
    )
    assert response.status_code == 200, response.text
    derived = (await get_item(client, org, item["id"]))["content"]
    assert (derived["facts"]["price"], derived["locale"]) == ("€15", "es")


async def test_the_cancelled_page_is_in_the_language_of_the_organisation(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    store: FakeAssetStore,
    signed_post: SignedPost,
) -> None:
    await publish_landing(client, org, rt, campaign)
    response = await signed_post(CHANGES, {"delivery_id": "d-1", "type": "cancelled"})
    assert response.status_code == 200, response.text
    key = page_key(campaign)
    assert store.objects[key].data == landing.render_cancelled(campaign["event"], "es").encode()
    assert "<p>Este evento se ha cancelado.</p>" in store.text(key)


async def test_the_ended_page_is_in_the_language_of_the_organisation(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    store: FakeAssetStore,
) -> None:
    await publish_landing(client, org, rt, campaign)
    clock.set(datetime.fromisoformat(EVENT_DATE) + timedelta(days=7))
    await worker.tick(rt, clock.now())
    await worker.wait_for_background()
    key = page_key(campaign)
    assert store.objects[key].data == landing.render_ended(campaign["event"], "es").encode()
    assert "<p>Este evento ha terminado.</p>" in store.text(key)
