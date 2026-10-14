"""Landing page rendering (architecture §12; FR-8)."""

import hashlib
import json
import re
import unicodedata
from importlib import resources
from typing import Any

import pytest

from promotor import hashing
from promotor.hosting import landing
from promotor.schemas.enums import Locale

POSTER_URL = "https://assets.test/posters/" + "ab" * 32 + ".png"


def _content(**changes: Any) -> dict[str, Any]:
    content: dict[str, Any] = {
        "meta_title": "Midsummer Jazz Night",
        "meta_description": "An evening of jazz in the courtyard.",
        "body_html": "<h1>Midsummer Jazz Night</h1><p>An evening of jazz.</p>",
        "json_ld": {"@context": "https://schema.org", "@type": "Event", "name": "Jazz Night"},
        "poster_sha256": "ab" * 32,
        "template_version": "1",
    }
    content.update(changes)
    return content


def _json_ld(html: str) -> Any:
    [block] = re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    return json.loads(block)


def test_the_page_has_the_meta_tags_the_body_the_poster_and_the_json_ld() -> None:
    html = landing.render_landing(_content(), poster_url=POSTER_URL)
    assert html.startswith("<!doctype html>")
    assert "<title>Midsummer Jazz Night</title>" in html
    assert '<meta name="description" content="An evening of jazz in the courtyard.">' in html
    assert "<h1>Midsummer Jazz Night</h1><p>An evening of jazz.</p>" in html
    assert f'<img class="poster" src="{POSTER_URL}" alt="Midsummer Jazz Night">' in html
    assert _json_ld(html) == _content()["json_ld"]


def test_a_page_without_a_poster_has_no_poster_image() -> None:
    html = landing.render_landing(_content(poster_sha256=None), poster_url=None)
    assert "<img" not in html


def test_the_same_content_always_renders_the_same_bytes() -> None:
    first = landing.render_landing(_content(), poster_url=POSTER_URL)
    # Key order is not part of the content: the hash does not see it, nor does the page.
    reordered = dict(reversed(list(_content().items())))
    reordered["json_ld"] = dict(reversed(list(reordered["json_ld"].items())))
    assert landing.render_landing(reordered, poster_url=POSTER_URL) == first


def test_content_with_the_same_hash_renders_the_same_bytes() -> None:
    composed = _content(meta_title="Café night")
    decomposed = _content(meta_title=unicodedata.normalize("NFD", "Café night"))
    assert composed["meta_title"] != decomposed["meta_title"]
    assert hashing.content_hash(composed) == hashing.content_hash(decomposed)
    assert landing.render_landing(composed, poster_url=None) == landing.render_landing(
        decomposed, poster_url=None
    )


def test_different_content_renders_different_bytes() -> None:
    assert landing.render_landing(_content(), poster_url=None) != landing.render_landing(
        _content(meta_description="Something else."), poster_url=None
    )


def test_an_unknown_template_version_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown landing template version"):
        landing.render_landing(_content(template_version="99"), poster_url=None)


def test_the_template_version_stamped_on_new_content_has_a_template() -> None:
    assert landing.TEMPLATE_VERSION in landing.TEMPLATES


def test_meta_fields_are_escaped() -> None:
    html = landing.render_landing(
        _content(
            meta_title="</title><script>alert(1)</script>",
            meta_description='"><script>alert(2)</script>',
        ),
        poster_url=None,
    )
    assert "<script>alert" not in html
    assert "&lt;/title&gt;&lt;script&gt;alert(1)" in html
    assert 'content="&#34;&gt;&lt;script&gt;alert(2)' in html


@pytest.mark.parametrize(
    ("body", "gone"),
    [
        ("<p>Hi</p><script>alert('x')</script>", "alert("),
        ('<p onclick="steal()">Hi</p>', "steal()"),
        ('<a href="javascript:steal()">tickets</a>', "javascript:"),
        ('<img src="x" onerror="steal()">', "steal()"),
        ('<iframe src="https://evil.test"></iframe><p>Hi</p>', "iframe"),
        ("<style>body{background:url(https://evil.test)}</style><p>Hi</p>", "evil.test"),
        ('<form action="https://evil.test"><input name="card"></form>', "evil.test"),
        ("<svg><script>steal()</script></svg>", "steal()"),
        ('<p style="position:fixed">Hi</p>', "position:fixed"),
        ("<p>Hi</p><!-- <script>steal()</script> -->", "steal()"),
    ],
)
def test_script_injection_in_the_body_does_not_reach_the_page(body: str, gone: str) -> None:
    html = landing.render_landing(_content(body_html=body), poster_url=None)
    assert gone not in html
    # The only script element is the JSON-LD data block, and nothing carries an event handler.
    assert re.findall(r"<script[^>]*>", html) == ['<script type="application/ld+json">']
    assert not re.search(r"\son\w+\s*=", html)


def test_ordinary_markup_survives_sanitising() -> None:
    body = (
        "<h2>Line-up</h2><ul><li><strong>Trio</strong></li></ul>"
        '<p>Book at <a href="https://host.test/tickets">the box office</a>.</p>'
    )
    html = landing.render_landing(_content(body_html=body), poster_url=None)
    assert "<h2>Line-up</h2><ul><li><strong>Trio</strong></li></ul>" in html
    assert (
        '<a href="https://host.test/tickets" rel="noopener noreferrer">the box office</a>' in html
    )


def test_json_ld_cannot_break_out_of_its_script_element() -> None:
    json_ld = {
        "@type": "Event",
        "name": "</script><script>alert(1)</script>",
        "description": "a & b <!--  ",
    }
    html = landing.render_landing(_content(json_ld=json_ld), poster_url=None)
    assert "</script><script>" not in html
    assert html.count("</script>") == 1
    # Escaped inside the block, and still the same data once parsed.
    assert _json_ld(html) == json_ld


def test_the_page_forbids_scripts_with_a_content_security_policy() -> None:
    html = landing.render_landing(_content(), poster_url=None)
    assert "Content-Security-Policy" in html and "default-src 'none'" in html


@pytest.mark.parametrize(
    ("body", "removed"),
    [
        ("<h1>Jazz</h1><p>An evening<br>of jazz.</p>", []),
        ('<p>Book <a href="https://host.test/t">here</a> &amp; enjoy</p>', []),
        # Things the sanitiser rewrites but does not remove.
        ("<p>Unclosed<p>paragraphs", []),
        ("<table><tr><td>1</td></tr></table>", []),
        ("<p>Hi</p><!-- a note -->", []),
        ("<p>Hi</p><script>alert(1)</script>", ["<script>"]),
        ('<p onclick="x()">Hi</p>', ["onclick on <p>"]),
        ('<a href="javascript:x()">t</a>', ["href on <a>"]),
        ('<iframe src="https://evil.test"></iframe>', ["<iframe>", "src on <iframe>"]),
        ('<p style="color:red">Hi</p>', ["style on <p>"]),
    ],
)
def test_removed_by_sanitiser_names_what_would_not_be_published(
    body: str, removed: list[str]
) -> None:
    assert landing.removed_by_sanitiser(body) == removed


@pytest.mark.parametrize(
    ("json_ld", "is_event"),
    [
        ({"@type": "Event"}, True),
        ({"@type": ["Event", "MusicEvent"]}, True),
        ({"@type": "Place"}, False),
        ({"name": "Jazz"}, False),
        ({}, False),
    ],
)
def test_is_event_json_ld(json_ld: dict[str, Any], is_event: bool) -> None:
    assert landing.is_event_json_ld(json_ld) is is_event


@pytest.mark.parametrize(
    ("title", "slug"),
    [
        ("Midsummer Jazz Night", "midsummer-jazz-night"),
        ("  Café Olé — late!  ", "cafe-ole-late"),
        ("../../etc/passwd", "etc-passwd"),
        ("爵士之夜", "event"),
        ("x" * 200, "x" * 60),
    ],
)
def test_slugify(title: str, slug: str) -> None:
    assert landing.slugify(title) == slug


def test_the_landing_key_is_the_slug_and_a_short_campaign_id() -> None:
    campaign_id = "0f8fad5b-d9cb-469f-a165-70867728950e"
    key = landing.landing_key({"title": "Midsummer Jazz Night"}, campaign_id)
    assert key == "events/midsummer-jazz-night-0f8fad5b/index.html"
    assert landing.landing_key({}, campaign_id) == "events/event-0f8fad5b/index.html"


@pytest.mark.parametrize(
    ("render", "locale", "message"),
    [
        (landing.render_ended, "en", "This event has ended."),
        (landing.render_cancelled, "en", "This event has been cancelled."),
        (landing.render_ended, "es", "Este evento ha terminado."),
        (landing.render_cancelled, "es", "Este evento se ha cancelado."),
    ],
)
def test_the_ended_and_cancelled_pages_name_the_event_and_nothing_else(
    render: Any, locale: str, message: str
) -> None:
    html = render({"title": "Jazz <Night>", "venue": "The Courtyard"}, locale)
    assert html.startswith(f'<!doctype html>\n<html lang="{locale}">')
    assert "<h1>Jazz &lt;Night&gt;</h1>" in html
    assert f"<p>{message}</p>" in html
    assert '<meta name="robots" content="noindex">' in html
    assert "<script" not in html and "Courtyard" not in html
    assert "default-src 'none'" in html
    assert render({"title": "Jazz <Night>"}, locale) == html


def test_a_spanish_ended_or_cancelled_page_has_no_english_text() -> None:
    for render in (landing.render_ended, landing.render_cancelled):
        html = render({"title": "Noche de jazz"}, "es")
        assert "event" not in html.lower().replace("evento", "")


def test_an_unknown_locale_is_refused() -> None:
    with pytest.raises(ValueError):
        landing.render_ended({"title": "Jazz"}, "fr")


# --- Template version 2: the text on the first screen, the facts and the ticket link ---------

FACTS = {
    "event_date": "2026-08-01T20:00:00+02:00",
    "venue": "The Courtyard",
    "price": "€15",
    "ticket_url": "https://host.test/tickets/1001",
}


def _content_v2(**changes: Any) -> dict[str, Any]:
    return _content(**{"template_version": "2", "facts": dict(FACTS), **changes})


def test_new_content_gets_template_version_3() -> None:
    assert landing.TEMPLATE_VERSION == "3"


def test_version_2_shows_the_facts_then_the_body_then_the_ticket_link() -> None:
    html = landing.render_landing(_content_v2(), poster_url=POSTER_URL)
    date = (
        '<li><time datetime="2026-08-01T20:00:00+02:00">Saturday 1 August 2026, 20:00</time></li>'
    )
    link = '<p class="tickets"><a href="https://host.test/tickets/1001">Get tickets</a></p>'
    for part in (date, "<li>The Courtyard</li>", "<li>€15</li>", link):
        assert html.count(part) == 1
    order = [date, "<li>The Courtyard</li>", "<li>€15</li>", "<h1>Midsummer Jazz Night</h1>", link]
    assert sorted(order, key=html.index) == order
    # The poster is beside the text on a wide screen, and does not fill a narrow one.
    assert f'<div class="poster"><img src="{POSTER_URL}" alt="Midsummer Jazz Night"></div>' in html
    assert '<main class="with-poster">' in html
    assert "grid-template-columns" in html and "max-height:45vh" in html
    assert _json_ld(html) == _content()["json_ld"]


def test_version_2_without_a_poster_has_one_column() -> None:
    html = landing.render_landing(_content_v2(poster_sha256=None), poster_url=None)
    assert "<img" not in html and "<main>" in html


@pytest.mark.parametrize("missing", sorted(FACTS))
def test_version_2_leaves_out_a_fact_that_the_event_does_not_have(missing: str) -> None:
    html = landing.render_landing(_content_v2(facts={**FACTS, missing: None}), poster_url=None)
    assert html.count("<li>") == (3 if missing == "ticket_url" else 2)
    assert ("Get tickets" in html) is (missing != "ticket_url")


def test_version_2_with_no_facts_has_no_list_and_no_link() -> None:
    html = landing.render_landing(_content_v2(facts=dict.fromkeys(FACTS)), poster_url=None)
    assert "<ul" not in html and "<time" not in html and "Get tickets" not in html
    assert "<h1>Midsummer Jazz Night</h1>" in html


def test_version_2_escapes_the_facts() -> None:
    facts = {
        **FACTS,
        "venue": "<script>alert(1)</script>",
        "price": '"><img src=x onerror=steal()>',
        "ticket_url": 'https://host.test/t?a=1&b="><script>alert(2)</script>',
    }
    html = landing.render_landing(_content_v2(facts=facts), poster_url=None)
    assert "<script>alert" not in html and "<img src=x" not in html
    assert "<li>&lt;script&gt;alert(1)&lt;/script&gt;</li>" in html
    assert re.findall(r"<script[^>]*>", html) == ['<script type="application/ld+json">']
    assert 'href="https://host.test/t?a=1&amp;b=&#34;&gt;&lt;script&gt;' in html


def test_version_2_forbids_scripts_with_a_content_security_policy() -> None:
    html = landing.render_landing(_content_v2(), poster_url=None)
    assert "Content-Security-Policy" in html and "default-src 'none'" in html


def test_the_same_version_2_content_always_renders_the_same_bytes() -> None:
    first = landing.render_landing(_content_v2(), poster_url=POSTER_URL)
    reordered = dict(reversed(list(_content_v2().items())))
    reordered["facts"] = dict(reversed(list(FACTS.items())))
    assert landing.render_landing(reordered, poster_url=POSTER_URL) == first
    assert first != landing.render_landing(
        _content_v2(facts={**FACTS, "price": "€16"}), poster_url=POSTER_URL
    )


@pytest.mark.parametrize(
    ("event_date", "text"),
    [
        ("2026-08-01T20:00:00+02:00", "Saturday 1 August 2026, 20:00"),
        # The wall-clock time of the offset that the date carries, not UTC.
        ("2026-12-31T23:30:00-05:00", "Thursday 31 December 2026, 23:30"),
        ("2027-01-04T09:05:00Z", "Monday 4 January 2027, 09:05"),
    ],
)
def test_event_date_text(event_date: str, text: str) -> None:
    assert landing.event_date_text(event_date) == text


def test_the_date_text_does_not_follow_the_locale_of_the_process() -> None:
    import locale

    before = locale.setlocale(locale.LC_TIME)
    try:
        try:
            locale.setlocale(locale.LC_TIME, "es_ES.UTF-8")
        except locale.Error:
            pytest.skip("this system has no Spanish locale")
        assert landing.event_date_text(FACTS["event_date"]) == "Saturday 1 August 2026, 20:00"
    finally:
        locale.setlocale(locale.LC_TIME, before)


def test_facts_of_an_event_are_the_four_that_the_page_shows() -> None:
    event = {
        "title": "Jazz",
        "eventDate": "2026-08-01T20:00:00+02:00",
        "venue": "The Courtyard",
        "ticketUrl": "https://host.test/tickets/1001",
    }
    assert landing.facts_of(event) == {**FACTS, "price": None}


def test_version_2_stays_english_and_has_no_lang() -> None:
    # Pages are live with version 2: it renders the same bytes as before version 3 (EV-2, EV-6).
    html = landing.render_landing(_content_v2(), poster_url=None)
    assert html.startswith("<!doctype html>\n<html>\n")
    assert "Saturday 1 August 2026, 20:00" in html and ">Get tickets</a>" in html


# --- Template version 3: the fixed text in the language of the organisation -----------------


def _content_v3(locale: str, **changes: Any) -> dict[str, Any]:
    return _content_v2(**{"template_version": "3", "locale": locale, **changes})


@pytest.mark.parametrize(
    ("locale", "date", "tickets"),
    [
        ("en", "Saturday 1 August 2026, 20:00", "Get tickets"),
        ("es", "sábado, 1 de agosto de 2026, 20:00", "Comprar entradas"),
    ],
)
def test_version_3_writes_the_fixed_text_in_the_language_of_the_content(
    locale: str, date: str, tickets: str
) -> None:
    html = landing.render_landing(_content_v3(locale), poster_url=POSTER_URL)
    assert html.startswith(f'<!doctype html>\n<html lang="{locale}">\n')
    assert f'<time datetime="2026-08-01T20:00:00+02:00">{date}</time>' in html
    assert f'<a href="https://host.test/tickets/1001">{tickets}</a>' in html
    # The layout is the layout of version 2.
    version_2 = landing.render_landing(_content_v2(), poster_url=POSTER_URL)
    assert html.replace(f' lang="{locale}"', "", 1) == version_2.replace(
        "Saturday 1 August 2026, 20:00", date
    ).replace(">Get tickets<", f">{tickets}<")
    assert "default-src 'none'" in html
    assert re.findall(r"<script[^>]*>", html) == ['<script type="application/ld+json">']


def test_a_spanish_version_3_page_has_no_fixed_english_text() -> None:
    html = landing.render_landing(_content_v3("es"), poster_url=POSTER_URL)
    for text in ("Get tickets", "Saturday", "August"):
        assert text not in html


def test_the_locale_is_part_of_what_the_hash_fixes() -> None:
    english, spanish = _content_v3("en"), _content_v3("es")
    assert hashing.content_hash(english) != hashing.content_hash(spanish)
    assert landing.render_landing(english, poster_url=None) != landing.render_landing(
        spanish, poster_url=None
    )
    reordered = dict(reversed(list(spanish.items())))
    assert landing.render_landing(reordered, poster_url=None) == landing.render_landing(
        spanish, poster_url=None
    )


@pytest.mark.parametrize(
    ("event_date", "text"),
    [
        ("2026-08-01T20:00:00+02:00", "sábado, 1 de agosto de 2026, 20:00"),
        ("2026-10-26T19:00:00+01:00", "lunes, 26 de octubre de 2026, 19:00"),
        ("2026-12-30T23:30:00-05:00", "miércoles, 30 de diciembre de 2026, 23:30"),
        ("2027-01-04T09:05:00Z", "lunes, 4 de enero de 2027, 09:05"),
    ],
)
def test_event_date_text_es(event_date: str, text: str) -> None:
    assert landing.event_date_text_es(event_date) == text


def test_there_is_text_for_each_locale() -> None:
    assert set(landing.PAGE_TEXT) == set(Locale)


def test_version_1_still_renders_as_it_did() -> None:
    # A page that was published with version 1 must reconcile with the same bytes (EV-6).
    html = landing.render_landing(_content(), poster_url=POSTER_URL)
    assert '<main>\n<img class="poster"' in html
    assert "<ul" not in html and "Get tickets" not in html


@pytest.mark.parametrize(
    ("name", "sha256"),
    [
        ("landing_v1.html.j2", "000e9e9461c8c844305b1d4cdcf64f113a00a1340924de83ebb199c4e1786579"),
        ("_page_v1.css.j2", "24b31c08dcc6f9952b44a4764f1b8cc33169b71fde924c84245556554cf08e07"),
        ("landing_v2.html.j2", "574e7db475fe7413d657fd69592304b440133dafcefa28aedd11bcc7700d86ee"),
        ("_landing_v2.css.j2", "f84292df1f94b801b8885090aace22b09f55aeca3a276bd6ae6eaaa3d6beed38"),
    ],
)
def test_a_template_that_pages_were_published_with_is_never_edited(name: str, sha256: str) -> None:
    # Pages are live with versions 1 and 2 (architecture §12). A change to the page is a new
    # version.
    template = resources.files("promotor.hosting") / "templates" / name
    assert hashlib.sha256(template.read_bytes()).hexdigest() == sha256
