"""The campaign pages of the console against the real api app (architecture §20.3, §20.6):
the list, the new campaign form, one campaign with its items, and each action on an item."""

import html
import json
import re
from collections.abc import Callable
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from promotor.config import Settings
from promotor.console import pages, urls
from promotor.console.auth import FORM_TOKEN_FIELD
from promotor.console.pages.campaigns import EVENT_FIELDS, EVENT_TAB, tab_path
from promotor.runtime import Runtime
from promotor.schemas import EventIn
from tests.console.conftest import TESTER, ApiCalls
from tests.fakes.clock import FakeClock
from tests.fakes.promokit import FakePromoKit
from tests.helpers import Org, approve, find_item, get_item
from tests.scheduling import fake_channel, fake_only, tick

Submit = Callable[..., Any]

# What a tester types in the new campaign form.
TYPED_EVENT = {
    "title": "Console Jazz Night",
    "description": "An evening of jazz in the courtyard.",
    "eventDate": "2026-12-01T19:30",
    "time_zone": "Europe/Madrid",
    "venue": "The Courtyard",
    "price": "€12",
    "ticketUrl": "https://host.test/tickets/console-jazz",
    "category": "music",
    "imageUrl": "https://host.test/images/jazz.jpg",
    "email_list_id": "aud_123",
}


@pytest.fixture
def settings(settings: Settings) -> Settings:
    # Every item goes to the recording fake channel.
    return fake_only(settings)


def _campaign_path(campaign: dict[str, Any]) -> str:
    return urls.campaign(campaign["id"])


def _event_details(campaign: dict[str, Any]) -> str:
    """The view of the campaign page with the event details, the poster and the forms that
    make a draft again."""
    return tab_path(campaign["id"], EVENT_TAB)


def _sent(api_calls: ApiCalls, method: str, suffix: str) -> list[httpx.Request]:
    return [
        request
        for request in api_calls.requests
        if request.method == method and request.url.path.endswith(suffix)
    ]


async def _after(console: httpx.AsyncClient, response: httpx.Response) -> httpx.Response:
    """The page that an action sends the browser to."""
    assert response.status_code == 303, response.text
    return await console.get(response.headers["location"])


def _card(page: httpx.Response, item: dict[str, Any]) -> str:
    """The part of a campaign page that shows one item."""
    marker = page.text.index(f'id="item-{item["id"]}"')
    start = page.text.rindex("<section", 0, marker)
    # A card has no section in it, so it ends at the first end tag.
    return page.text[start : page.text.index("</section>", marker)]


# --- The list and the new campaign form -------------------------------------------------------


async def test_the_campaign_list_shows_each_campaign_with_a_link(
    console: httpx.AsyncClient, campaign: dict[str, Any], api_calls: ApiCalls
) -> None:
    response = await console.get(urls.CAMPAIGNS)
    assert response.status_code == 200
    assert api_calls.lines() == ["GET /v1/campaigns"]
    assert f'<a href="{_campaign_path(campaign)}">Midsummer Jazz Night</a>' in response.text
    # Four columns, and each heading is different from the others.
    headings = re.findall(r'<th scope="col">([^<]+)</th>', response.text)
    assert headings == ["Event", "Date", "Event status", "Campaign status"]
    # The event date is a date for people, in the time zone of the venue. The reference of the
    # event is a technical value: it is in the event details of the campaign, not in the list.
    assert "Tuesday 1 December 2026, 19:30" in response.text
    assert "2026-12-01" not in response.text.replace('datetime="2026-12-01', "")
    assert "evt-1001" not in response.text
    assert '<span class="status ok" data-status="active">On sale</span>' in response.text
    assert (
        '<span class="status info" data-status="active">Campaign in progress</span>'
        in response.text
    )


async def test_the_campaign_list_with_no_campaign(console: httpx.AsyncClient) -> None:
    response = await console.get(urls.CAMPAIGNS)
    assert response.status_code == 200
    assert "There are no campaigns." in response.text
    assert f'href="{urls.CAMPAIGN_NEW}"' in response.text


async def test_the_event_form_has_only_the_fields_of_the_contract(read_form: Any) -> None:
    # EV-10: the event fields of architecture §7, the time zone of the date, the list ID of
    # the email provider and the form token. No field takes recipient data.
    form = await read_form(urls.CAMPAIGN_NEW, urls.CAMPAIGNS)
    assert set(form.fields) == {*EVENT_FIELDS, "time_zone", "email_list_id", FORM_TOKEN_FIELD}
    # The console makes the reference; the tester does not type it (§19 item 61).
    assert {*EVENT_FIELDS, "host_event_ref"} == set(EventIn.model_fields)
    # The field starts with the time zone of the dates that the pages show.
    assert form.fields["time_zone"] == "Europe/Madrid"


async def test_an_added_field_of_the_event_form_is_refused(
    submit: Submit, api_calls: ApiCalls, promokit: FakePromoKit
) -> None:
    response = await submit(
        urls.CAMPAIGN_NEW,
        urls.CAMPAIGNS,
        {**TYPED_EVENT, "recipient_email": "member@example.org"},
    )
    assert response.status_code == 400
    assert 'data-error-code="validation_error"' in response.text
    assert "<code>recipient_email</code>: Extra inputs are not permitted" in response.text
    assert "member@example.org" not in response.text
    assert _sent(api_calls, "POST", "/campaigns") == []
    assert promokit.requests == []


async def test_a_campaign_is_made_from_the_form(
    console: httpx.AsyncClient, submit: Submit, api_calls: ApiCalls
) -> None:
    response = await submit(urls.CAMPAIGN_NEW, urls.CAMPAIGNS, TYPED_EVENT)
    assert response.status_code == 303
    (request,) = _sent(api_calls, "POST", "/campaigns")
    body = json.loads(request.content)
    event = body["event"]
    # The local time and the zone are sent with the UTC offset of that zone at that time.
    assert event["eventDate"] == "2026-12-01T19:30:00+01:00"
    assert re.fullmatch(r"console-jazz-night-[0-9a-f]{8}", event["host_event_ref"])
    assert {name: event[name] for name in ("title", "venue", "price", "category")} == {
        "title": "Console Jazz Night",
        "venue": "The Courtyard",
        "price": "€12",
        "category": "music",
    }
    assert event["ticketUrl"] == "https://host.test/tickets/console-jazz"
    assert body["email_list_id"] == "aud_123"
    assert set(event) == {*EVENT_FIELDS, "host_event_ref"}

    page = await _after(console, response)
    assert page.status_code == 200
    assert "The campaign is made." in page.text
    assert "<h1>Console Jazz Night</h1>" in page.text
    assert "Tuesday 1 December 2026, 19:30" in page.text
    # The reference, the exact date and the tester are technical values: they are in the
    # event details.
    assert event["host_event_ref"] not in page.text
    details = await console.get(tab_path(page.url.path.rsplit("/", 1)[1], EVENT_TAB))
    assert details.status_code == 200
    assert f"<code>{event['host_event_ref']}</code>" in details.text
    assert '<span class="event-date">2026-12-01 19:30 UTC+01:00</span>' in details.text
    assert f"by <code>{TESTER}</code>" in details.text


async def test_each_event_gets_its_own_reference_with_permitted_characters_only(
    submit: Submit, api_calls: ApiCalls
) -> None:
    typed = {"title": "¡Fiesta! Año Nuevo / 2027 @ La Sala", "description": "Una fiesta."}
    for _ in range(2):
        response = await submit(urls.CAMPAIGN_NEW, urls.CAMPAIGNS, typed)
        assert response.status_code == 303
    first, second = (
        json.loads(request.content)["event"] for request in _sent(api_calls, "POST", "/campaigns")
    )
    assert first["host_event_ref"] != second["host_event_ref"]
    assert re.fullmatch(r"fiesta-a-o-nuevo-2027-la-sala-[0-9a-f]{8}", first["host_event_ref"])
    # The optional fields that were not typed are not sent.
    assert set(first) == {"host_event_ref", "title", "description"}


@pytest.mark.parametrize(
    ("change", "location"),
    [
        ({"description": ""}, "description"),
        ({"time_zone": "Mars/Olympus"}, "time_zone"),
        ({"time_zone": ""}, "time_zone"),
        ({"eventDate": "next tuesday"}, "eventDate"),
        ({"eventDate": "2026-12-01T19:30+01:00"}, "eventDate"),
        ({"email_list_id": "member@example.org"}, "email_list_id"),
    ],
)
async def test_an_event_that_is_not_valid_is_refused_and_the_form_keeps_what_was_typed(
    submit: Submit, api_calls: ApiCalls, change: dict[str, str], location: str
) -> None:
    response = await submit(urls.CAMPAIGN_NEW, urls.CAMPAIGNS, {**TYPED_EVENT, **change})
    assert response.status_code == 400
    assert 'data-error-code="validation_error"' in response.text
    assert f"<code>{location}</code>: " in response.text
    assert 'value="Console Jazz Night"' in response.text
    assert _sent(api_calls, "POST", "/campaigns") == []


async def test_a_502_from_promokit_is_shown_as_try_again(
    submit: Submit, promokit: FakePromoKit, api_calls: ApiCalls
) -> None:
    promokit.unreachable = True
    response = await submit(urls.CAMPAIGN_NEW, urls.CAMPAIGNS, TYPED_EVENT)
    assert response.status_code == 502
    assert len(_sent(api_calls, "POST", "/campaigns")) == 1
    assert "The service did not answer. Try again." in response.text
    assert 'data-error-status="502"' in response.text
    # The form is there again, with what the tester typed.
    assert 'value="Console Jazz Night"' in response.text
    assert 'value="Europe/Madrid"' in response.text


# --- One campaign -----------------------------------------------------------------------------


async def test_the_campaign_page_shows_each_item_with_its_content_and_state(
    console: httpx.AsyncClient, campaign: dict[str, Any], api_calls: ApiCalls
) -> None:
    page = await console.get(_campaign_path(campaign))
    assert page.status_code == 200
    assert api_calls.lines() == [f"GET /v1/campaigns/{campaign['id']}"]
    assert len(campaign["items"]) == 9
    # The poster is not published as an item: it is in the event details, not in the tabs.
    details = await console.get(_event_details(campaign))
    assert details.status_code == 200
    for item in campaign["items"]:
        card = _card(details if item["kind"] == "poster" else page, item)
        assert f'data-content-hash="{item["content_hash"]}"' in card
        assert f'data-status="{item["status"]}"' in card
        assert f'href="{urls.item(campaign["id"], item["id"])}"' in card

    post = find_item(campaign, "social", "x", "lastcall")
    card = _card(page, post)
    assert f'<p class="content-text">{post["content"]["text"]}</p>' in card
    # The default slot, 48 hours before the event, with its zone.
    assert '<span class="slot">2026-11-29 18:30 UTC</span>' in card
    assert "source: default" in card
    # The same time as a date for people, in the time zone of the venue.
    assert "Planned for <time" in card and "Sunday 29 November 2026, 19:30</time>" in card

    email = find_item(campaign, "email")
    card = _card(page, email)
    assert "Midsummer Jazz Night (v1)" in card and "no slot" in card
    # The HTML is shown in a frame that runs no script, and as source.
    assert '<iframe class="rendered-html" sandbox srcdoc="&lt;p&gt;' in card

    poster = find_item(campaign, "poster")
    sha256 = poster["content"]["sha256"]
    assert f'src="{urls.poster(sha256)}"' in _card(details, poster)
    assert f'id="item-{poster["id"]}"' not in page.text
    assert f'src="{urls.poster(sha256)}"' in _card(page, find_item(campaign, "landing"))
    instagram = find_item(campaign, "social", "instagram", "announce")
    assert f'src="{urls.poster(sha256)}"' in _card(page, instagram)
    # The poster is not approved or published: it has no action.
    assert "<form" not in _card(details, poster)


async def test_a_landing_item_is_shown_in_the_order_of_the_published_page(
    console: httpx.AsyncClient, campaign: dict[str, Any]
) -> None:
    landing = find_item(campaign, "landing")
    content = landing["content"]
    body = html.escape(content["body_html"])
    for path in (_campaign_path(campaign), urls.item(campaign["id"], landing["id"])):
        page = (await console.get(path)).text
        # The preview box holds the poster first, then the text in a frame that runs no script.
        box = page[page.index('<div class="landing-preview">') :]
        box = box[: box.index("</div>")]
        poster = box.index(
            f'<img class="landing-preview-poster" src="{urls.poster(content["poster_sha256"])}"'
        )
        frame = box.index('<iframe class="rendered-html" sandbox srcdoc="')
        assert poster < frame < box.index(body)
        # The poster is on the console page, where the session applies: it is not in the frame.
        assert "/posters/" not in box[frame:]
        # The tester is told how the preview and the published page differ.
        note = page.index("This is a preview of the structure")
        assert "The published page is the exact result." in page[note : page.index(box)]
        # The source and the JSON-LD stay below the preview.
        below = page[page.index(box) + len(box) :]
        assert f'<pre class="raw-source">{body}</pre>' in below
        assert "JSON-LD" in below and '"@type": "Event"' in below
        # The approve form carries the hash and the facts version that the page showed (D2).
        assert f'name="content_hash" value="{landing["content_hash"]}"' in page
        assert f'name="facts_version" value="{landing["facts_version"]}"' in page


def _landing_shown(**changes: Any) -> str:
    template = pages.environment.from_string(
        '{% from "campaigns/_item.html" import item_content with context %}{{ item_content(item) }}'
    )
    content = {
        "meta_title": "Jazz", "meta_description": "An evening", "template_version": "v1",
        "body_html": "<p>Come to the courtyard.</p>", "json_ld": {"@type": "Event"},
        "poster_sha256": None, "facts": None, "locale": None,
    }  # fmt: skip
    item = {"kind": "landing", "content_hash": "a" * 64, "published_url": None}
    content.update({name: changes.pop(name) for name in list(changes) if name in content})
    item.update(changes)
    shown: str = template.render(
        item=SimpleNamespace(**item, content=SimpleNamespace(**content)), urls=urls
    )
    return shown


def test_the_landing_preview_shows_the_facts_in_the_order_of_the_published_page() -> None:
    facts = SimpleNamespace(
        event_date="2026-12-01T19:30:00+01:00",
        venue="The <Courtyard>",
        price="€12",
        ticket_url="https://host.test/tickets/1",
    )
    shown = _landing_shown(facts=facts)
    order = [
        # A date for people, not the value of the api.
        '<dd><time datetime="2026-12-01T19:30:00+01:00">Tuesday 1 December 2026, 19:30</time></dd>',
        "<dd>The &lt;Courtyard&gt;</dd>",
        "<dd>€12</dd>",
        '<iframe class="rendered-html" sandbox',
        "<dd>https://host.test/tickets/1</dd>",
    ]
    assert sorted(order, key=shown.index) == order
    assert "with the facts of the event" in shown
    # A page of template version 1 has no facts, and the preview shows none.
    assert "landing-preview-facts" not in _landing_shown()


def test_the_landing_preview_shows_the_language_of_the_page() -> None:
    # The fixed text of the published page is in this language (architecture §12).
    shown = _landing_shown(template_version="3", locale="es")
    assert "<dt>Language of the page</dt><dd>Spanish (es)</dd>" in shown
    assert "<dd>English (en)</dd>" in _landing_shown(template_version="3", locale="en")
    # Content before template version 3 has no language: its page is English.
    assert "Language of the page" not in _landing_shown()


def test_a_landing_item_with_no_poster_shows_the_text_only() -> None:
    shown = _landing_shown()
    assert "<img" not in shown
    # The frame holds the text of the item and nothing else.
    assert 'sandbox srcdoc="&lt;p&gt;Come to the courtyard.&lt;/p&gt;" title="' in shown
    assert "published-page" not in shown


def test_the_landing_preview_escapes_the_content_of_the_item() -> None:
    # The content comes from promo-kit or from an edit: it cannot end the attribute or the frame.
    hostile = '"></iframe><script>alert(1)</script>'
    shown = _landing_shown(body_html=hostile, meta_title=hostile, poster_sha256="b" * 64)
    assert "<script" not in shown and "alert(1)</script>" not in shown
    assert shown.count("<iframe") == shown.count("</iframe>") == 1
    escaped = html.escape(hostile).replace("&quot;", "&#34;")
    assert f'alt="{escaped}" />' in shown
    assert f'<iframe class="rendered-html" sandbox srcdoc="{escaped}" title="' in shown


def test_a_published_landing_item_links_to_the_published_page() -> None:
    address = "https://pages.test/events/jazz/index.html"
    link = (
        f'<a class="published-page" href="{address}" rel="noreferrer">Open the published page</a>'
    )
    assert link in _landing_shown(published_url=address)
    # Only a web address is a link: a different scheme in an `href` can run a script.
    assert "href" not in _landing_shown(published_url="javascript:alert(1)")


async def test_the_campaign_page_links_to_the_proposals_and_the_host_stand_in(
    console: httpx.AsyncClient, campaign: dict[str, Any]
) -> None:
    page = await console.get(_campaign_path(campaign))
    # The suggestions are an area of the shell on each page of the campaign.
    assert f'<a href="{urls.proposals(campaign["id"])}">Suggestions</a>' in page.text
    # The host stand-in is a test tool: only the event details link to it.
    assert urls.standin(campaign["id"]) not in page.text
    assert f'href="{_event_details(campaign)}">Event details</a>' in page.text
    details = await console.get(_event_details(campaign))
    link = (
        f'<a class="button quiet" href="{urls.standin(campaign["id"])}">Open the host stand-in</a>'
    )
    assert link in details.text


async def test_a_campaign_that_does_not_exist_is_a_404_with_the_api_code(
    console: httpx.AsyncClient, campaign: dict[str, Any]
) -> None:
    missing = "00000000-0000-0000-0000-000000000000"
    page = await console.get(urls.campaign(missing))
    assert page.status_code == 404
    assert 'data-error-code="campaign_not_found"' in page.text
    # An item that is not of the campaign.
    assert (await console.get(urls.item(campaign["id"], missing))).status_code == 404


async def test_an_item_with_an_asset_error_is_shown_with_the_message(
    console: httpx.AsyncClient, submit: Submit, promokit: FakePromoKit, read_form: Any
) -> None:
    promokit.asset_errors = {"email": "The model refused the brief"}
    page = await _after(console, await submit(urls.CAMPAIGN_NEW, urls.CAMPAIGNS, TYPED_EVENT))
    assert page.status_code == 200
    start = page.text.index(">Email</a></h2>")
    card = page.text[page.text.rindex("<section", 0, start) : page.text.index("</section>", start)]
    assert 'class="card item failed"' in card
    assert '<span class="status bad" data-status="error">Not made</span>' in card
    # The text does not name an internal service (the admin design guidelines, "Words").
    assert "This draft was not made: The model refused the brief" in card
    assert "promo-kit" not in card
    assert "This item has no content." in card
    # There is no content to approve, so there is no approve form.
    assert "/approve" not in card and "/schedule" in card
    # The other assets are complete.
    assert page.text.count('data-status="error"') == 1
    # The item page has no edit form for it.
    item_path = re.search(r'href="(/campaigns/[0-9a-f-]+/items/[0-9a-f-]+)"', card)
    assert item_path
    item_page = await console.get(item_path.group(1))
    assert item_page.status_code == 200
    assert "This item has no content to edit." in item_page.text
    assert "/content" not in item_page.text


# --- The poster -------------------------------------------------------------------------------


async def test_the_poster_route_passes_the_image_on(
    console: httpx.AsyncClient,
    campaign: dict[str, Any],
    promokit: FakePromoKit,
    api_calls: ApiCalls,
    org: Org,
) -> None:
    sha256 = find_item(campaign, "poster")["content"]["sha256"]
    response = await console.get(urls.poster(sha256))
    assert response.status_code == 200
    assert response.content == promokit.poster_png()
    assert response.headers["content-type"] == "image/png"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"].startswith("private")
    assert api_calls.lines() == [f"GET /v1/blobs/{sha256}"]
    # The console sends the key; the browser never gets it (§19 item 58).
    assert api_calls.last.headers["Authorization"] == f"Bearer {org.api_key}"
    assert org.api_key not in str(response.headers)


async def test_a_poster_that_the_api_does_not_have_is_a_404(
    console: httpx.AsyncClient, api_calls: ApiCalls
) -> None:
    response = await console.get(urls.poster("0" * 64))
    assert response.status_code == 404
    assert 'data-error-code="blob_not_found"' in response.text
    # A value that is not a hash does not go to the api.
    api_calls.clear()
    assert (await console.get(urls.poster("not-a-hash"))).status_code == 400
    assert len(api_calls) == 0


# --- Edit and regenerate ----------------------------------------------------------------------


async def test_the_item_page_has_the_edit_form_of_its_kind(
    campaign: dict[str, Any], read_form: Any, console: httpx.AsyncClient
) -> None:
    def edit(item: dict[str, Any]) -> tuple[str, str]:
        return (
            urls.item(campaign["id"], item["id"]),
            urls.item_content(campaign["id"], item["id"]),
        )

    post = find_item(campaign, "social", "x", "announce")
    form = await read_form(*edit(post))
    assert form.fields == {FORM_TOKEN_FIELD: form.token, "text": post["content"]["text"]}

    email = find_item(campaign, "email")
    form = await read_form(*edit(email))
    assert set(form.fields) == {FORM_TOKEN_FIELD, "subject", "body_html"}
    assert form.fields["body_html"] == email["content"]["body_html"]

    landing = find_item(campaign, "landing")
    form = await read_form(*edit(landing))
    assert set(form.fields) == {
        FORM_TOKEN_FIELD,
        "meta_title",
        "meta_description",
        "body_html",
        "json_ld",
    }
    assert json.loads(form.fields["json_ld"]) == landing["content"]["json_ld"]

    poster = find_item(campaign, "poster")
    page = await console.get(urls.item(campaign["id"], poster["id"]))
    assert "The poster is changed only by regenerating it" in page.text
    assert "/content" not in page.text


async def test_an_edit_makes_a_new_version_and_the_page_shows_it(
    console: httpx.AsyncClient,
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    submit: Submit,
    api_calls: ApiCalls,
) -> None:
    post = find_item(campaign, "social", "x", "announce")
    await approve(client, org, post)
    page_path = urls.item(campaign["id"], post["id"])
    response = await submit(
        page_path,
        urls.item_content(campaign["id"], post["id"]),
        # A browser sends the line break of a text area as CR LF.
        {"text": "Doors open at seven.\r\nCome early."},
    )
    assert response.status_code == 303 and response.headers["location"].startswith(page_path)
    assert json.loads(api_calls.last.content) == {
        "content": {"text": "Doors open at seven.\nCome early."}
    }
    page = await _after(console, response)
    assert "The content is saved." in page.text
    assert '<p class="content-text">Doors open at seven.\nCome early.</p>' in page.text
    # The edit voided the approval (EV-3): the page shows the item as a draft.
    assert 'data-status="draft"' in page.text and "not valid, by" in page.text
    assert (await get_item(client, org, post["id"]))["version_no"] == 2


async def test_a_landing_page_that_is_saved_with_no_change_keeps_its_hash(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], submit: Submit
) -> None:
    landing = find_item(campaign, "landing")
    response = await submit(
        urls.item(campaign["id"], landing["id"]),
        urls.item_content(campaign["id"], landing["id"]),
    )
    assert response.status_code == 303
    after = await get_item(client, org, landing["id"])
    assert after["content_hash"] == landing["content_hash"] and after["version_no"] == 1


async def test_an_edit_that_the_api_refuses_is_shown_with_its_code(
    console: httpx.AsyncClient,
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    submit: Submit,
    api_calls: ApiCalls,
    form_token: Callable[..., str],
) -> None:
    post = find_item(campaign, "social", "x", "announce")
    action = urls.item_content(campaign["id"], post["id"])
    page_path = urls.item(campaign["id"], post["id"])
    # No text: the api refuses the content of the item.
    refused = await submit(page_path, action, {"text": ""})
    assert refused.status_code == 400
    assert 'data-error-code="invalid_content"' in refused.text
    assert "<code>text</code>: " in refused.text
    assert len(_sent(api_calls, "PUT", "/content")) == 1
    assert post["content"]["text"] in refused.text

    # JSON that is not valid does not go to the api.
    landing = find_item(campaign, "landing")
    api_calls.clear()
    invalid = await submit(
        urls.item(campaign["id"], landing["id"]),
        urls.item_content(campaign["id"], landing["id"]),
        {"json_ld": "{not json", "meta_title": "A title that the tester typed"},
    )
    assert invalid.status_code == 400
    assert "<code>json_ld</code>: This is not valid JSON" in invalid.text
    assert _sent(api_calls, "PUT", "/content") == []
    # The form keeps what was typed.
    assert 'value="A title that the tester typed"' in invalid.text and "{not json" in invalid.text
    # JSON with too many levels is refused in the same way.
    deep = await submit(
        urls.item(campaign["id"], landing["id"]),
        urls.item_content(campaign["id"], landing["id"]),
        {"json_ld": "[" * 100_000},
    )
    assert deep.status_code == 400
    assert "<code>json_ld</code>: This is not valid JSON" in deep.text
    assert _sent(api_calls, "PUT", "/content") == []

    # A published item cannot be changed: a `409` with the api's code and details.
    await approve(client, org, post)
    await tick(rt)
    # The page of a published item has no edit form: its status does not permit an edit. A
    # form of a page that was shown before the item was published is still refused.
    assert action not in (await console.get(page_path)).text
    conflict = await console.post(
        action, data={FORM_TOKEN_FIELD: form_token(console), "text": "Too late"}
    )
    assert conflict.status_code == 409
    assert 'data-error-code="not_editable"' in conflict.text
    assert "The request was refused." in conflict.text
    assert "<code>status</code>: published" in conflict.text


async def test_an_asset_is_regenerated_with_a_hint(
    console: httpx.AsyncClient,
    campaign: dict[str, Any],
    submit: Submit,
    api_calls: ApiCalls,
    promokit: FakePromoKit,
) -> None:
    action = urls.asset_regenerate(campaign["id"], "email")
    response = await submit(_event_details(campaign), action, {"tweak_hint": "Make it shorter"})
    assert api_calls.last.url.path == f"/v1/campaigns/{campaign['id']}/assets/email/regenerate"
    assert json.loads(api_calls.last.content) == {"tweak_hint": "Make it shorter"}
    # The browser goes to the tab that shows the new draft.
    assert response.headers["location"].startswith(tab_path(campaign["id"], "email") + "&")
    page = await _after(console, response)
    assert "The email is made again." in page.text
    assert "Midsummer Jazz Night (v2) [Make it shorter]" in page.text

    # With no hint, the body has none. The poster is in the event details.
    response = await submit(
        _event_details(campaign), urls.asset_regenerate(campaign["id"], "poster")
    )
    assert response.status_code == 303
    assert response.headers["location"].startswith(_event_details(campaign) + "&")
    assert json.loads(api_calls.last.content) == {}
    sha256 = (await get_campaign_poster(console, campaign)).group(1)
    assert sha256 != find_item(campaign, "poster")["content"]["sha256"]
    poster = await console.get(urls.poster(sha256))
    assert poster.content == promokit.poster_png()


async def get_campaign_poster(console: httpx.AsyncClient, campaign: dict[str, Any]) -> Any:
    page = await console.get(_event_details(campaign))
    found = re.search(r'src="/posters/([0-9a-f]{64})"', page.text)
    assert found
    return found


async def test_a_regeneration_that_promokit_does_not_answer_is_shown_as_try_again(
    console: httpx.AsyncClient, campaign: dict[str, Any], submit: Submit, promokit: FakePromoKit
) -> None:
    promokit.unreachable = True
    action = urls.asset_regenerate(campaign["id"], "social")
    response = await submit(_event_details(campaign), action)
    assert response.status_code == 502
    assert "The service did not answer. Try again." in response.text
    # The event details are there again, with the form for the next try.
    assert f'action="{action}"' in response.text
    # The content did not change.
    post = find_item(campaign, "social", "x", "announce")
    assert post["content"]["text"] in _card(await console.get(_campaign_path(campaign)), post)


# --- Approve ----------------------------------------------------------------------------------


async def test_an_item_is_approved_with_the_values_that_the_page_showed(
    console: httpx.AsyncClient,
    campaign: dict[str, Any],
    read_form: Any,
    send_form: Any,
    api_calls: ApiCalls,
) -> None:
    email = find_item(campaign, "email")
    form = await read_form(_campaign_path(campaign), urls.item_approve(campaign["id"], email["id"]))
    assert form.fields["content_hash"] == email["content_hash"]
    assert form.fields["facts_version"] == str(email["facts_version"])
    response = await send_form(form)
    assert json.loads(api_calls.last.content) == {
        "content_hash": email["content_hash"],
        "facts_version": email["facts_version"],
    }
    page = await _after(console, response)
    assert "The item is approved." in page.text
    card = _card(page, email)
    assert 'data-status="approved"' in card
    assert f"valid, by <code>{TESTER}</code> at 2026-10-02 09:00 UTC" in card
    assert f"Approved by {TESTER} on <time" in card and "Friday 2 October 2026, 11:00" in card


async def test_an_approval_of_changed_content_is_shown_as_look_again(
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    read_form: Any,
    send_form: Any,
) -> None:
    post = find_item(campaign, "social", "x", "mid")
    action = urls.item_approve(campaign["id"], post["id"])
    form = await read_form(_campaign_path(campaign), action)
    # A different member of staff changes the item after the page was shown.
    edited = await client.put(
        f"/v1/items/{post['id']}/content",
        json={"content": {"text": "A text that the tester did not see"}},
        headers=org.headers,
    )
    assert edited.status_code == 200
    response = await send_form(form)
    assert response.status_code == 409
    assert "The content changed. Look again." in response.text
    assert 'data-error-code="hash_mismatch"' in response.text
    # The page shows the current content, with a form for its hash.
    assert '<p class="content-text">A text that the tester did not see</p>' in response.text
    again = await read_form(response, action)
    assert again.fields["content_hash"] == edited.json()["content_hash"] != post["content_hash"]
    after = await get_item(client, org, post["id"])
    assert after["status"] == "draft" and after["approval"] is None

    # The form of the page that was shown again approves the content that it showed.
    assert (await send_form(again)).status_code == 303
    assert (await get_item(client, org, post["id"]))["status"] == "scheduled"


async def test_an_approval_after_a_fact_change_is_shown_as_look_again(
    campaign: dict[str, Any],
    event: dict[str, Any],
    read_form: Any,
    send_form: Any,
    signed_post: Any,
) -> None:
    post = find_item(campaign, "social", "x", "mid")
    form = await read_form(_campaign_path(campaign), urls.item_approve(campaign["id"], post["id"]))
    change = {"delivery_id": "d-1", "type": "updated", "event": {**event, "venue": "The Hall"}}
    assert (await signed_post("/v1/events/evt-1001/changes", change)).status_code == 200
    response = await send_form(form)
    assert response.status_code == 409
    assert "The content changed. Look again." in response.text
    assert 'data-error-code="facts_changed"' in response.text
    assert "<code>current_facts_version</code>: 2" in response.text


async def test_an_approval_that_is_refused_for_another_reason_shows_the_api_code(
    campaign: dict[str, Any], read_form: Any, send_form: Any, signed_post: Any
) -> None:
    post = find_item(campaign, "social", "x", "mid")
    form = await read_form(_campaign_path(campaign), urls.item_approve(campaign["id"], post["id"]))
    sold_out = {"delivery_id": "d-1", "type": "sold_out"}
    assert (await signed_post("/v1/events/evt-1001/changes", sold_out)).status_code == 200
    response = await send_form(form)
    assert response.status_code == 409
    assert 'data-error-code="event_sold_out"' in response.text
    assert "The content changed" not in response.text
    assert post["content"]["text"] in response.text


async def test_an_approve_form_with_no_hash_is_refused_by_the_console(
    campaign: dict[str, Any], read_form: Any, send_form: Any, api_calls: ApiCalls
) -> None:
    post = find_item(campaign, "social", "x", "mid")
    form = await read_form(_campaign_path(campaign), urls.item_approve(campaign["id"], post["id"]))
    api_calls.clear()
    response = await send_form(form, {"content_hash": None})
    assert response.status_code == 400
    assert len(api_calls) == 0


# --- Slots and publishing ---------------------------------------------------------------------


async def test_a_slot_is_typed_as_a_local_time_and_sent_with_its_offset(
    console: httpx.AsyncClient, campaign: dict[str, Any], submit: Submit, api_calls: ApiCalls
) -> None:
    email = find_item(campaign, "email")
    action = urls.item_schedule(campaign["id"], email["id"])
    response = await submit(
        _campaign_path(campaign),
        action,
        {"scheduled_at": "2026-11-20T10:00", "time_zone": "Europe/Madrid"},
    )
    assert (api_calls.last.method, api_calls.last.url.path) == (
        "PUT",
        f"/v1/items/{email['id']}/schedule",
    )
    assert json.loads(api_calls.last.content) == {
        "scheduled_at": "2026-11-20T10:00:00+01:00",
        "publish_now": False,
    }
    page = await _after(console, response)
    assert (
        "The planned time is Friday 20 November 2026, 10:00. Status: Needs your approval."
        in page.text
    )
    card = _card(page, email)
    assert '<span class="slot">2026-11-20 09:00 UTC</span>' in card and "source: override" in card

    # In summer the same zone has a different offset.
    await submit(page, action, {"scheduled_at": "2027-07-01T10:00", "time_zone": "Europe/Madrid"})
    assert json.loads(api_calls.last.content)["scheduled_at"] == "2027-07-01T10:00:00+02:00"


async def test_a_slot_that_is_refused_is_shown_with_the_api_code(
    campaign: dict[str, Any], submit: Submit, api_calls: ApiCalls
) -> None:
    email = find_item(campaign, "email")
    action = urls.item_schedule(campaign["id"], email["id"])
    past = await submit(
        _campaign_path(campaign), action, {"scheduled_at": "2026-01-01T10:00", "time_zone": "UTC"}
    )
    assert past.status_code == 400
    assert 'data-error-code="slot_in_past"' in past.text
    assert "<code>now</code>: 2026-10-02T09:00:00+00:00" in past.text
    # The campaign page is there, for the next action.
    assert f'action="{action}"' in past.text

    api_calls.clear()
    for typed in (
        {"scheduled_at": ""},
        {"scheduled_at": "2026-11-20T10:00", "time_zone": "Nowhere/Town"},
    ):
        response = await submit(_campaign_path(campaign), action, typed)
        assert response.status_code == 400
        assert 'data-error-code="validation_error"' in response.text
    assert _sent(api_calls, "PUT", "/schedule") == []


async def test_publish_now_sends_an_approved_item_and_the_page_shows_the_link(
    console: httpx.AsyncClient,
    rt: Runtime,
    campaign: dict[str, Any],
    submit: Submit,
    api_calls: ApiCalls,
    form_token: Callable[..., str],
) -> None:
    email = find_item(campaign, "email")
    path = _campaign_path(campaign)
    publish = urls.item_publish_now(campaign["id"], email["id"])

    # Not approved: the page does not show the action, the api refuses it, and nothing is
    # sent.
    assert publish not in (await console.get(path)).text
    refused = await console.post(publish, data={FORM_TOKEN_FIELD: form_token(console)})
    assert refused.status_code == 409
    assert 'data-error-code="not_approved"' in refused.text
    await tick(rt)
    assert fake_channel(rt).calls == []

    assert (await submit(path, urls.item_approve(campaign["id"], email["id"]))).status_code == 303
    response = await submit(path, publish)
    assert json.loads(api_calls.last.content) == {"publish_now": True}
    page = await _after(console, response)
    assert "The item is due now." in page.text
    assert 'data-status="scheduled"' in _card(page, email)

    await tick(rt)
    assert len(fake_channel(rt).calls) == 1
    # The campaign page shows the current state on each load (§19 item 57).
    card = _card(await console.get(path), email)
    assert 'data-status="published"' in card
    assert '<a class="published-link" href="' in card
    assert "2026-10-02 09:00 UTC" in card
    # Issue 40: the time and the link are in separate elements, each on its own line.
    assert re.search(
        r'<p class="when">Published on <time [^>]*>Friday 2 October 2026, 11:00</time></p>\s*'
        r'<p class="published"><a class="published-link" href="[^"]+" rel="noreferrer">',
        card,
    )


async def test_a_failed_item_is_shown_with_its_failure_code(
    console: httpx.AsyncClient,
    rt: Runtime,
    clock: FakeClock,
    campaign: dict[str, Any],
    submit: Submit,
) -> None:
    post = find_item(campaign, "social", "x", "lastcall")
    path = _campaign_path(campaign)
    assert (await submit(path, urls.item_approve(campaign["id"], post["id"]))).status_code == 303
    slot = {"scheduled_at": "2026-10-02T10:00", "time_zone": "UTC"}
    response = await submit(path, urls.item_schedule(campaign["id"], post["id"]), slot)
    assert response.status_code == 303
    # No worker runs until long after the slot: the item missed it.
    clock.advance(timedelta(days=2))
    await tick(rt)
    card = _card(await console.get(path), post)
    assert 'class="card item failed"' in card
    assert 'data-status="failed"' in card
    assert '<code class="failure-code">missed_slot</code>' in card
    assert fake_channel(rt).calls == []


async def test_an_item_whose_slot_passed_is_shown_as_late(
    console: httpx.AsyncClient,
    client: httpx.AsyncClient,
    org: Org,
    clock: FakeClock,
    event: dict[str, Any],
) -> None:
    # The event is a day away: the last-call slot passed before the campaign was made.
    event["eventDate"] = (clock.now() + timedelta(days=1)).isoformat()
    response = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    assert response.status_code == 201, response.text
    campaign = response.json()
    path = _campaign_path(campaign)
    page = await console.get(path)
    late = '<p class="message failure slot-passed">The slot has passed.'
    assert late in _card(page, find_item(campaign, "social", "x", "lastcall"))
    assert "slot-passed" not in _card(page, find_item(campaign, "social", "x", "mid"))


# --- Pause, resume, cancel and the kill switch ------------------------------------------------


async def test_an_item_is_paused_resumed_and_cancelled(
    console: httpx.AsyncClient,
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    submit: Submit,
    api_calls: ApiCalls,
) -> None:
    post = find_item(campaign, "social", "x", "mid")
    await approve(client, org, post)
    path = _campaign_path(campaign)

    paused = await submit(path, urls.item_pause(campaign["id"], post["id"]))
    assert api_calls.lines()[-1] == f"POST /v1/items/{post['id']}/pause"
    page = await _after(console, paused)
    assert "The item is paused." in page.text
    card = _card(page, post)
    assert 'data-status="paused"' in card and "paused from scheduled" in card

    resumed = await submit(page, urls.item_resume(campaign["id"], post["id"]))
    assert api_calls.lines()[-1] == f"POST /v1/items/{post['id']}/resume"
    page = await _after(console, resumed)
    assert "The item is not paused now. Status: Approved and planned." in page.text
    assert 'data-status="scheduled"' in _card(page, post)

    cancelled = await submit(page, urls.item_cancel(campaign["id"], post["id"]))
    assert api_calls.lines()[-1] == f"POST /v1/items/{post['id']}/cancel"
    page = await _after(console, cancelled)
    assert "The item is cancelled." in page.text
    assert 'data-status="cancelled"' in _card(page, post)


@pytest.mark.parametrize("action", [urls.item_pause, urls.item_resume])
async def test_an_action_that_the_api_refuses_is_shown_with_its_code_and_details(
    console: httpx.AsyncClient,
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    form_token: Callable[..., str],
    action: Callable[[str, str], str],
) -> None:
    # A draft cannot be paused, and an item that is not paused cannot be resumed. The page
    # does not show these actions for a draft; the api refuses a form that is sent all the same.
    post = find_item(campaign, "social", "x", "mid")
    path = action(campaign["id"], post["id"])
    assert path not in (await console.get(_campaign_path(campaign))).text
    response = await console.post(path, data={FORM_TOKEN_FIELD: form_token(console)})
    assert response.status_code == 409
    assert "The request was refused." in response.text
    assert 'data-error-code="invalid_transition"' in response.text
    assert "<code>from</code>: draft" in response.text
    # The page is the campaign page as it is now.
    assert post["content"]["text"] in _card(response, post)
    assert (await get_item(client, org, post["id"]))["status"] == "draft"


async def test_an_action_on_an_item_that_does_not_exist_is_a_404(
    campaign: dict[str, Any], console: httpx.AsyncClient, form_token: Callable[..., str]
) -> None:
    missing = "00000000-0000-0000-0000-000000000000"
    response = await console.post(
        urls.item_cancel(campaign["id"], missing), data={FORM_TOKEN_FIELD: form_token(console)}
    )
    assert response.status_code == 404
    assert 'data-error-code="item_not_found"' in response.text


async def test_the_kill_switch_cancels_each_pending_item_of_the_event(
    console: httpx.AsyncClient,
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    submit: Submit,
    api_calls: ApiCalls,
) -> None:
    published = find_item(campaign, "social", "x", "announce")
    await approve(client, org, published)
    await tick(rt)
    assert len(fake_channel(rt).calls) == 1
    pending = find_item(campaign, "social", "x", "mid")
    await approve(client, org, pending)

    # The campaign page has the danger button, which opens the confirmation. The button is a
    # link: the campaign page itself has no form that stops the posts.
    stop = urls.kill_switch(campaign["id"])
    start = await console.get(_campaign_path(campaign))
    assert f'<a class="button danger" href="{stop}">Stop all planned posts</a>' in start.text
    assert f'action="{stop}"' not in start.text
    # The confirmation names the event and the result, and stops nothing.
    api_calls.clear()
    confirmation = await console.get(stop)
    assert confirmation.status_code == 200
    assert api_calls.lines() == [f"GET /v1/campaigns/{campaign['id']}"]
    assert "<h1>Stop all planned posts for Midsummer Jazz Night?</h1>" in confirmation.text
    assert "7 items of this campaign are not published yet." in confirmation.text
    assert "You cannot undo this." in confirmation.text
    assert '<button type="submit" class="danger-fill">Stop the posts</button>' in confirmation.text
    assert f'href="{_campaign_path(campaign)}">Keep the posts</a>' in confirmation.text
    assert (await get_item(client, org, pending["id"]))["status"] == "scheduled"

    response = await submit(confirmation, stop)
    assert api_calls.lines()[-2:] == [
        f"GET /v1/campaigns/{campaign['id']}",
        "POST /v1/events/evt-1001/cancel-pending",
    ]
    page = await _after(console, response)
    # Each item that can be published and is not published: nine, less the poster and one.
    assert "All planned posts are stopped: 7 items are cancelled." in page.text
    assert 'data-status="cancelled"' in _card(page, pending)
    assert 'data-status="published"' in _card(page, published)
    # The page says when the posts were stopped, and has no stop button now.
    assert "All planned posts of this event were stopped on <time" in page.text
    assert "Friday 2 October 2026, 11:00</time>." in page.text
    assert "Stop all planned posts</a>" not in page.text

    # Nothing that was pending is sent after it (EV-5).
    await tick(rt)
    assert len(fake_channel(rt).calls) == 1


def test_a_published_address_that_is_not_a_web_address_is_not_a_link() -> None:
    template = pages.environment.from_string(
        '{% from "campaigns/_item.html" import item_state with context %}{{ item_state(item) }}'
    )

    def shown(url: str) -> str:
        item = SimpleNamespace(
            status="published", asset_status="ok", kind="email", scheduled_at=None,
            slot_source="none", approval=None, paused_from=None, published_at=None,
            published_url=url, published_ref="ref-1", version_no=None, content_hash=None,
            origin="kit", failure_code=None,
        )  # fmt: skip
        return template.render(item=item, when=lambda value: "")

    assert '<a class="published-link" href="https://x.test/post-1"' in shown(
        "https://x.test/post-1"
    )
    unsafe = shown("javascript:alert(1)")
    assert "href" not in unsafe and "<code>javascript:alert(1)</code>" in unsafe
