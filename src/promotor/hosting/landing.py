"""Landing page rendering (architecture §12; FR-8). Owner: Phase A.3.

Rendering is a pure function of the content and the poster's URL: the same content always gives
the same bytes, so the hash staff approved fixes what is published (D2). A template file is never
edited once a page has been published with it — a change to the page is a new template version.
The same holds for a style file and for the code that formats a value for a template.
"""

import json
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from typing import Any

import nh3
from jinja2 import Environment, PackageLoader, StrictUndefined
from markupsafe import Markup

from promotor import hashing
from promotor.schemas.enums import Locale

# Part of a landing item's content, so the approved hash fixes the rendered output (§12).
# Campaign creation stamps new landing content with this value.
TEMPLATE_VERSION = "3"

TEMPLATES: dict[str, str] = {
    "1": "landing_v1.html.j2",
    "2": "landing_v2.html.j2",
    "3": "landing_v3.html.j2",
}
ENDED_TEMPLATE = "ended_v2.html.j2"
CANCELLED_TEMPLATE = "cancelled_v2.html.j2"

HTML_CONTENT_TYPE = "text/html; charset=utf-8"

# What `body_html` may hold. Fixed here rather than left to the sanitiser's defaults, so an
# upgrade of the library cannot change what a published page contains.
ALLOWED_TAGS: frozenset[str] = frozenset(
    {
        "a", "abbr", "b", "blockquote", "br", "caption", "cite", "code", "dd", "div", "dl", "dt",
        "em", "figcaption", "figure", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "i", "img", "li",
        "mark", "ol", "p", "pre", "q", "s", "small", "span", "strong", "sub", "sup", "table",
        "tbody", "td", "tfoot", "th", "thead", "time", "tr", "u", "ul",
    }
)  # fmt: skip
ALLOWED_ATTRIBUTES: dict[str, frozenset[str]] = {
    "a": frozenset({"href", "title"}),
    "abbr": frozenset({"title"}),
    "img": frozenset({"src", "alt", "width", "height"}),
    "ol": frozenset({"start"}),
    "td": frozenset({"colspan", "rowspan"}),
    "th": frozenset({"colspan", "rowspan", "scope"}),
    "time": frozenset({"datetime"}),
}
ALLOWED_URL_SCHEMES: frozenset[str] = frozenset({"http", "https", "mailto", "tel"})
_LINK_REL = "noopener noreferrer"

# The event fields that a page shows from template version 2, by their name in the `facts` of
# the content (architecture §5).
FACT_FIELDS: dict[str, str] = {
    "event_date": "eventDate",
    "venue": "venue",
    "price": "price",
    "ticket_url": "ticketUrl",
}

# English names, from here and not from the locale of the process: the approved hash fixes the
# output (§12).
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MONTHS = (
    "January", "February", "March", "April", "May", "June", "July", "August", "September",
    "October", "November", "December",
)  # fmt: skip

# Spanish names, as the ticket system writes them.
_WEEKDAYS_ES = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
_MONTHS_ES = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre",
    "octubre", "noviembre", "diciembre",
)  # fmt: skip

_SLUG_MAX_LENGTH = 60
_SHORT_ID_LENGTH = 8

_env = Environment(
    loader=PackageLoader("promotor.hosting", "templates"),
    autoescape=True,
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
)


def sanitise_body(body_html: str) -> str:
    """`body_html` with everything outside the allow-list removed: scripts, styles, event
    handlers, frames, forms and URLs that are not plain links."""
    return nh3.clean(
        body_html,
        tags=set(ALLOWED_TAGS),
        attributes={tag: set(names) for tag, names in ALLOWED_ATTRIBUTES.items()},
        url_schemes=set(ALLOWED_URL_SCHEMES),
        link_rel=_LINK_REL,
        strip_comments=True,
    )


class _Markup(HTMLParser):
    """Counts every element and every attribute in a piece of HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: Counter[tuple[str, str | None]] = Counter()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.found[(tag, None)] += 1
        for name, _ in attrs:
            self.found[(tag, name)] += 1


def _markup(html: str) -> Counter[tuple[str, str | None]]:
    parser = _Markup()
    parser.feed(html)
    parser.close()
    return parser.found


def removed_by_sanitiser(body_html: str) -> list[str]:
    """The elements and attributes of `body_html` that would not reach the published page.

    Empty for clean HTML. The sanitiser also rewrites harmless things — it closes open tags and
    adds `rel` to links — so the two are compared by what they contain, not byte for byte.
    """
    removed = _markup(body_html) - _markup(sanitise_body(body_html))
    return sorted(
        f"<{tag}>" if attribute is None else f"{attribute} on <{tag}>" for tag, attribute in removed
    )


def json_ld_script(json_ld: Mapping[str, Any]) -> str:
    """`json_ld` as the body of a `<script type="application/ld+json">` element: one line, keys
    sorted, and with nothing that could end the element or start markup."""
    text = json.dumps(
        json_ld, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    for char in ("<", ">", "&", " ", " "):
        text = text.replace(char, f"\\u{ord(char):04x}")
    return text


def is_event_json_ld(json_ld: Any) -> bool:
    """Whether `json_ld` describes a schema.org `Event` (FR-8)."""
    if not isinstance(json_ld, Mapping):
        return False
    kind = json_ld.get("@type")
    return kind == "Event" or (isinstance(kind, list) and "Event" in kind)


def facts_of(event: Mapping[str, Any]) -> dict[str, Any]:
    """The `facts` of new landing content: what the page shows of this event payload."""
    return {name: event.get(field) for name, field in FACT_FIELDS.items()}


def event_date_text(event_date: str) -> str:
    """`2026-08-01T20:00:00+02:00` as `Saturday 1 August 2026, 20:00`: the wall-clock time of the
    offset that the date carries."""
    at = datetime.fromisoformat(event_date)
    return f"{_WEEKDAYS[at.weekday()]} {at.day} {_MONTHS[at.month - 1]} {at.year}, {at:%H:%M}"


def event_date_text_es(event_date: str) -> str:
    """`2026-08-01T20:00:00+02:00` as `sábado, 1 de agosto de 2026, 20:00`: the wall-clock time of
    the offset that the date carries."""
    at = datetime.fromisoformat(event_date)
    weekday, month = _WEEKDAYS_ES[at.weekday()], _MONTHS_ES[at.month - 1]
    return f"{weekday}, {at.day} de {month} de {at.year}, {at:%H:%M}"


@dataclass(frozen=True)
class PageText:
    """The fixed text of the public pages in one language (architecture §12). Part of what a
    page renders to, so it is never edited once a page has been published with it."""

    event_date: Callable[[str], str]
    tickets: str
    cancelled: str
    ended: str


PAGE_TEXT: dict[Locale, PageText] = {
    Locale.EN: PageText(
        event_date=event_date_text,
        tickets="Get tickets",
        cancelled="This event has been cancelled.",
        ended="This event has ended.",
    ),
    Locale.ES: PageText(
        event_date=event_date_text_es,
        tickets="Comprar entradas",
        cancelled="Este evento se ha cancelado.",
        ended="Este evento ha terminado.",
    ),
}


def render_landing(content: Mapping[str, Any], *, poster_url: str | None) -> str:
    """Render landing content to static HTML with the template named by `template_version`, in
    the language of its `locale`. Content before template version 3 has no `locale`: English."""
    # Content that hashes the same renders the same: the hash is over NFC-normalised strings.
    content = hashing.normalise(content)
    try:
        template = TEMPLATES[content["template_version"]]
    except KeyError:
        raise ValueError(
            f"unknown landing template version: {content.get('template_version')!r}"
        ) from None
    locale = Locale(content.get("locale") or Locale.EN)
    text = PAGE_TEXT[locale]
    return _env.get_template(template).render(
        lang=locale.value,
        text=text,
        meta_title=content["meta_title"],
        meta_description=content["meta_description"],
        body_html=Markup(sanitise_body(content["body_html"])),
        json_ld=Markup(json_ld_script(content["json_ld"])),
        poster_url=poster_url,
        # Template version 1 shows no facts, and its content has none.
        facts=_shown_facts(content.get("facts") or {}, text),
    )


def _shown_facts(facts: Mapping[str, Any], text: PageText) -> dict[str, Any]:
    event_date = facts.get("event_date")
    return {
        "event_date": event_date,
        "event_date_text": text.event_date(event_date) if event_date else None,
        "venue": facts.get("venue"),
        "price": facts.get("price"),
        "ticket_url": facts.get("ticket_url"),
    }


def render_ended(event: Mapping[str, Any], locale: str) -> str:
    """The page that replaces a landing page once its event is over (FR-8), in the language of
    the organisation."""
    lang = Locale(locale)
    return _env.get_template(ENDED_TEMPLATE).render(
        lang=lang.value, title=_title(event), sentence=PAGE_TEXT[lang].ended
    )


def render_cancelled(event: Mapping[str, Any], locale: str) -> str:
    """The page that replaces a landing page when its event is cancelled (FR-6), in the language
    of the organisation."""
    lang = Locale(locale)
    return _env.get_template(CANCELLED_TEMPLATE).render(
        lang=lang.value, title=_title(event), sentence=PAGE_TEXT[lang].cancelled
    )


def _title(event: Mapping[str, Any]) -> str:
    return str(event.get("title") or "Event")


def slugify(text: str) -> str:
    """Lower-case ASCII words joined by hyphens; "event" if nothing is left."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    return slug[:_SLUG_MAX_LENGTH].strip("-") or "event"


def landing_key(event: Mapping[str, Any], campaign_id: str) -> str:
    """The object key of a campaign's landing page: `events/<slug>-<short id>/index.html`."""
    short_id = campaign_id.replace("-", "")[:_SHORT_ID_LENGTH]
    return f"events/{slugify(_title(event))}-{short_id}/index.html"
