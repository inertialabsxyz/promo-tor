"""Landing page rendering (architecture §12; FR-8)."""

import json
import re
import unicodedata
from typing import Any

import pytest

from promotor import hashing
from promotor.hosting import landing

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
    ("render", "message"),
    [
        (landing.render_ended, "This event has ended."),
        (landing.render_cancelled, "This event has been cancelled."),
    ],
)
def test_the_ended_and_cancelled_pages_name_the_event_and_nothing_else(
    render: Any, message: str
) -> None:
    html = render({"title": "Jazz <Night>", "venue": "The Courtyard"})
    assert html.startswith("<!doctype html>")
    assert "<h1>Jazz &lt;Night&gt;</h1>" in html
    assert f"<p>{message}</p>" in html
    assert '<meta name="robots" content="noindex">' in html
    assert "<script" not in html and "Courtyard" not in html
    assert render({"title": "Jazz <Night>"}) == html
