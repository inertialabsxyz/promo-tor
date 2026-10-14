"""EV-8 — Channel constraints: the landing page.

The landing adapter rejects content that breaks its constraints — markup a published page cannot
contain, or no `Event` JSON-LD — at approval and again before publishing. And what it uploads is
exactly what the approved content renders to: the page, and the poster the content names (D2).
"""

from typing import Any

import httpx
import pytest
from tests.fakes.asset_store import FakeAssetStore
from tests.helpers import Org, approve, find_item, get_item, set_locale
from tests.hosting import (
    edit,
    hosted_assets,
    hosting_settings,
    install_store,
    landing_request,
    page_key,
    publish_landing,
)
from tests.stub_checks import bare_runtime

from promotor import hashing
from promotor.channels import registry
from promotor.channels.base import MemoryCheckpoint
from promotor.channels.landing import LandingAdapter
from promotor.config import Settings
from promotor.hosting import landing, poster
from promotor.publisher import pipeline
from promotor.runtime import Runtime
from promotor.schemas.enums import ChannelName


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return hosting_settings(settings)


@pytest.fixture
def store(rt: Runtime) -> FakeAssetStore:
    return install_store(rt)


def _content(**changes: Any) -> dict[str, Any]:
    content: dict[str, Any] = {
        "meta_title": "Midsummer Jazz Night",
        "meta_description": "An evening of jazz in the courtyard.",
        "body_html": "<h1>Midsummer Jazz Night</h1><p>An evening of jazz.</p>",
        "json_ld": {"@context": "https://schema.org", "@type": "Event", "name": "Jazz Night"},
        "poster_sha256": None,
        "template_version": "1",
    }
    content.update(changes)
    return content


async def _codes(content: dict[str, Any]) -> list[str]:
    adapter = LandingAdapter(bare_runtime())
    return [violation.code for violation in await adapter.validate(content)]


# --- The adapter rejects content that breaks its constraints ----------------------------------


def test_landing_items_are_routed_to_the_landing_adapter() -> None:
    adapter = registry.get_adapter(bare_runtime(), ChannelName.LANDING)
    assert isinstance(adapter, LandingAdapter)


async def test_clean_content_has_no_violations() -> None:
    assert await _codes(_content()) == []
    assert await _codes(_content(poster_sha256="ab" * 32)) == []


@pytest.mark.parametrize(
    "body",
    [
        "<p>Hi</p><script>alert(1)</script>",
        '<p onclick="steal()">Hi</p>',
        '<a href="javascript:steal()">tickets</a>',
        '<img src="https://host.test/a.png" onerror="steal()">',
        '<iframe src="https://evil.test"></iframe>',
        "<style>p{display:none}</style><p>Hi</p>",
        '<form action="https://evil.test"><input name="card"></form>',
    ],
)
async def test_markup_a_published_page_cannot_contain_is_a_violation(body: str) -> None:
    adapter = LandingAdapter(bare_runtime())
    [violation] = await adapter.validate(_content(body_html=body))
    assert violation.code == "unsafe_html"
    assert violation.field == "body_html"


@pytest.mark.parametrize(
    ("json_ld", "code"),
    [
        ({}, "json_ld_missing"),
        ({"@context": "https://schema.org", "name": "Jazz Night"}, "json_ld_not_event"),
        ({"@context": "https://schema.org", "@type": "Place"}, "json_ld_not_event"),
    ],
)
async def test_a_page_without_event_json_ld_is_a_violation(
    json_ld: dict[str, Any], code: str
) -> None:
    adapter = LandingAdapter(bare_runtime())
    [violation] = await adapter.validate(_content(json_ld=json_ld))
    assert (violation.code, violation.field) == (code, "json_ld")


async def test_an_unknown_template_version_is_a_violation() -> None:
    assert await _codes(_content(template_version="99")) == ["unknown_template_version"]


async def test_content_of_another_shape_is_a_violation() -> None:
    assert await _codes({"text": "a social post"}) == ["invalid_content"]
    assert await _codes({}) == ["invalid_content"]


async def test_every_violation_is_reported_at_once() -> None:
    content = _content(body_html="<script>x()</script>", json_ld={}, template_version="99")
    assert await _codes(content) == ["unknown_template_version", "unsafe_html", "json_ld_missing"]


async def test_unsafe_content_cannot_be_approved(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], store: FakeAssetStore
) -> None:
    item = find_item(campaign, "landing")
    edited = await edit(client, org, item, body_html="<p>Hi</p><script>alert(1)</script>")
    assert edited.status_code == 200, edited.text
    response = await client.post(
        f"/v1/items/{item['id']}/approve",
        json={
            "content_hash": edited.json()["content_hash"],
            "facts_version": edited.json()["facts_version"],
        },
        headers=org.headers,
    )
    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "constraint_violation"
    assert [violation["code"] for violation in body["details"]] == ["unsafe_html"]
    assert (await get_item(client, org, item["id"]))["status"] == "draft"
    assert store.puts == []


async def test_content_without_json_ld_cannot_be_approved(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    item = find_item(campaign, "landing")
    edited = await edit(client, org, item, json_ld={})
    response = await client.post(
        f"/v1/items/{item['id']}/approve",
        json={
            "content_hash": edited.json()["content_hash"],
            "facts_version": edited.json()["facts_version"],
        },
        headers=org.headers,
    )
    assert response.status_code == 409
    assert [violation["code"] for violation in response.json()["details"]] == ["json_ld_missing"]


async def test_content_that_breaks_a_constraint_after_approval_is_not_published(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    store: FakeAssetStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The gate validates again before publishing: here the template the content was approved
    # against is no longer shipped.
    approved = await approve(client, org, find_item(campaign, "landing"))
    monkeypatch.setattr(landing, "TEMPLATES", {})
    await pipeline.run_due(rt, rt.clock.now())
    failed = await get_item(client, org, approved["id"])
    assert (failed["status"], failed["failure_code"]) == ("failed", "constraint_violation")
    assert store.puts == []


# --- What is uploaded is exactly what the approved content renders to -------------------------


async def test_the_page_uploaded_is_exactly_what_the_approved_content_renders_to(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    store: FakeAssetStore,
) -> None:
    published = await publish_landing(client, org, rt, campaign)
    assert published["status"] == "published"
    content = published["content"]
    approved_hash = published["approval"]["content_hash"]
    assert hashing.content_hash(content) == approved_hash

    key = page_key(campaign)
    poster_url = store.public_url(poster.png_key(content["poster_sha256"]))
    expected = landing.render_landing(content, poster_url=poster_url).encode("utf-8")
    [put] = store.puts_of(key)
    assert put.data == expected
    assert put.content_type == "text/html; charset=utf-8"
    assert store.objects[key].data == expected

    [page] = await hosted_assets(rt, "landing")
    assert page.sha256 == hashing.sha256_hex(expected)
    assert page.public_url == published["published_url"] == store.public_url(key)


async def test_the_page_shows_the_facts_and_the_ticket_link_that_were_approved(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    store: FakeAssetStore,
) -> None:
    # The facts on the page are the facts in the approved content, and no others (FR-8, D2).
    published = await publish_landing(client, org, rt, campaign)
    facts = published["content"]["facts"]
    assert facts == landing.facts_of(campaign["event"])
    page = store.objects[page_key(campaign)].data.decode("utf-8")
    assert (
        '<time datetime="2026-12-01T19:30:00+01:00">Tuesday 1 December 2026, 19:30</time>' in page
    )
    assert "<li>The Courtyard</li>" in page and "<li>€12</li>" in page
    assert '<a href="https://host.test/tickets/evt-1001">Get tickets</a>' in page
    # No script, as the first template: the only script element is the JSON-LD data block.
    assert page.count("<script") == 1 and "default-src 'none'" in page


async def test_the_page_of_a_spanish_organisation_has_the_approved_spanish_text(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    event: dict[str, Any],
    store: FakeAssetStore,
) -> None:
    # The language is part of the approved content, so what is uploaded is what it renders to
    # (FR-8, D2), with no fixed English text.
    await set_locale(rt, org, "es")
    response = await client.post(
        "/v1/campaigns", json={"event": event, "email_list_id": "aud_123"}, headers=org.headers
    )
    assert response.status_code == 201, response.text
    campaign = response.json()
    published = await publish_landing(client, org, rt, campaign)
    assert published["content"]["locale"] == "es"
    page = store.objects[page_key(campaign)].data.decode("utf-8")
    assert page.startswith('<!doctype html>\n<html lang="es">')
    assert "martes, 1 de diciembre de 2026, 19:30" in page
    assert '<a href="https://host.test/tickets/evt-1001">Comprar entradas</a>' in page
    assert "Get tickets" not in page and "Tuesday" not in page
    assert page.count("<script") == 1 and "default-src 'none'" in page


async def test_a_language_with_no_text_is_a_violation() -> None:
    assert await _codes(_content(template_version="3", locale="es")) == []
    assert await _codes(_content(template_version="3", locale="fr")) == ["invalid_content"]


@pytest.mark.parametrize(
    "facts",
    [
        {"ticket_url": "javascript:alert(1)"},
        {"event_date": "not a date"},
        {"recipient": "a@b.test"},
    ],
)
async def test_facts_that_a_page_cannot_show_are_a_violation(facts: dict[str, Any]) -> None:
    content = _content(template_version="2", facts=facts)
    assert await _codes(content) == ["invalid_content"]


async def test_the_poster_uploaded_is_the_poster_the_approved_content_names(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    store: FakeAssetStore,
) -> None:
    published = await publish_landing(client, org, rt, campaign)
    sha256 = published["content"]["poster_sha256"]
    [put] = store.puts_of(poster.png_key(sha256))
    assert hashing.sha256_hex(put.data) == sha256
    assert put.content_type == "image/png"
    # Nothing else was uploaded: the page and its poster.
    assert sorted(put.key for put in store.puts) == sorted(
        [page_key(campaign), poster.png_key(sha256)]
    )


async def test_only_the_reapproved_content_is_uploaded_after_an_edit(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    store: FakeAssetStore,
) -> None:
    item = find_item(campaign, "landing")
    edited = (await edit(client, org, item, body_html="<p>The second draft.</p>")).json()
    await approve(client, org, edited)
    await pipeline.run_due(rt, rt.clock.now())
    html = store.text(page_key(campaign))
    assert "<p>The second draft.</p>" in html
    assert item["content"]["body_html"] not in html


async def test_content_handed_over_unsanitised_is_still_published_sanitised(
    org: Org, rt: Runtime, campaign: dict[str, Any], store: FakeAssetStore
) -> None:
    # Defence in depth: even if unsafe markup got past approval — here the adapter is handed
    # it directly — rendering removes it.
    item = find_item(campaign, "landing")
    unsafe = {**item["content"], "body_html": "<p>Hi</p><script>steal()</script>"}
    request = landing_request(org, campaign, item, content=unsafe)
    result = await LandingAdapter(rt).publish(request, MemoryCheckpoint())
    html = store.text(result.ref)
    assert "steal()" not in html
    assert "<script>" not in html
    assert "<p>Hi</p>" in html
