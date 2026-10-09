"""The Resend adapter's pure parts: constraints, the unsubscribe mapping, error classes.

Architecture §5, §11. Publishing against the fake Resend is in `tests/integration/` and
`tests/invariants/`.
"""

import hashlib
import time
import uuid
from typing import Any

import pytest
from tests.fakes import resend as fake_resend
from tests.stub_checks import bare_runtime

from promotor.channels import email
from promotor.channels.base import PublishRequest
from promotor.channels.email import ResendEmailAdapter, broadcast_name, map_unsubscribe
from promotor.db.models import CampaignItem, ContentVersion
from promotor.publisher import pipeline
from promotor.schemas.enums import ItemKind

VALID = {"subject": "Jazz Night", "body_html": "<p>Come along.</p><p>{{unsubscribe}}</p>"}


async def _codes(content: dict[str, Any]) -> list[tuple[str, str | None]]:
    violations = await ResendEmailAdapter(bare_runtime()).validate(content)
    return [(violation.code, violation.field) for violation in violations]


async def test_valid_email_content_has_no_violations() -> None:
    assert await _codes(VALID) == []


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"subject": ""}, [("subject_missing", "subject")]),
        ({"subject": "   "}, [("subject_missing", "subject")]),
        ({"subject": None}, [("subject_missing", "subject")]),
        ({"body_html": ""}, [("body_missing", "body_html")]),
        ({"body_html": " \n "}, [("body_missing", "body_html")]),
        ({"body_html": "<p>Come along.</p>"}, [("unsubscribe_missing", "body_html")]),
        # A link that only looks like one, or Resend's own tag typed in by hand, is not the
        # placeholder promo-kit emits.
        (
            {"body_html": "<p><a href='/unsubscribe'>Unsubscribe</a></p>"},
            [("unsubscribe_missing", "body_html")],
        ),
        (
            {"body_html": "<p>{{{RESEND_UNSUBSCRIBE_URL}}}</p>"},
            [("unsubscribe_missing", "body_html")],
        ),
        ({"body_html": "<p>{{{unsubscribe}}}</p>"}, [("unsubscribe_missing", "body_html")]),
        (
            {"subject": "", "body_html": "<p>Hi</p>"},
            [("subject_missing", "subject"), ("unsubscribe_missing", "body_html")],
        ),
    ],
)
async def test_each_constraint_is_reported(
    change: dict[str, Any], expected: list[tuple[str, str]]
) -> None:
    assert await _codes({**VALID, **change}) == expected


async def test_missing_fields_are_violations_not_errors() -> None:
    assert await _codes({}) == [("subject_missing", "subject"), ("body_missing", "body_html")]


LINK = '<a href="{{{RESEND_UNSUBSCRIBE_URL}}}">Unsubscribe</a>'


def test_the_unsubscribe_placeholder_in_an_href_becomes_resends_merge_tag() -> None:
    assert email.UNSUBSCRIBE_MERGE_TAG == "{{{RESEND_UNSUBSCRIBE_URL}}}"
    assert map_unsubscribe('<a href="{{unsubscribe}}">Unsubscribe</a>') == LINK
    assert map_unsubscribe("<a title='a > b' href='{{ unsubscribe }}'>Leave</a>") == (
        "<a title='a > b' href='{{{RESEND_UNSUBSCRIBE_URL}}}'>Leave</a>"
    )


def test_the_unsubscribe_placeholder_in_the_text_becomes_a_short_link() -> None:
    """Issue 50: promo-kit's template has the placeholder as the text of a paragraph, and the
    recipient saw the full unsubscribe address."""
    assert map_unsubscribe("<p>{{unsubscribe}}</p>") == f"<p>{LINK}</p>"
    assert map_unsubscribe("{{ unsubscribe }} and {{unsubscribe}}") == f"{LINK} and {LINK}"


def test_the_unsubscribe_placeholder_in_the_text_of_a_link_becomes_only_the_text() -> None:
    body = '<p><a href="{{unsubscribe}}">{{unsubscribe}}</a> or {{unsubscribe}}</p>'
    assert map_unsubscribe(body) == f"<p>{LINK} or {LINK}</p>"


@pytest.mark.parametrize(
    "opening",
    ['<a name="top">', '<a id="top"/>', '<a data-href="x">', '<a href="https://centre.test">'],
)
def test_only_an_unsubscribe_link_keeps_the_placeholder_as_its_text(opening: str) -> None:
    """An `a` element without the placeholder in its tag (a named anchor, frequently not
    closed; a link to a different address) is not an unsubscribe link. The placeholder after
    it must become the full link, or the email has no unsubscribe link."""
    assert map_unsubscribe(f"{opening}<p>{{{{unsubscribe}}}}</p>") == f"{opening}<p>{LINK}</p>"


def test_the_placeholder_in_a_conditional_comment_becomes_a_short_link() -> None:
    """Outlook shows what is in `<!--[if mso]>`, so the merge tag must not be text there."""
    assert map_unsubscribe(
        "<!--[if mso]><p>{{unsubscribe}}</p><![endif]-->"
        "<!--[if !mso]><!--><p>{{unsubscribe}}</p><!--<![endif]-->"
        '<!--[if (gte mso 9)|(IE)]><a href="{{unsubscribe}}">{{unsubscribe}}</a><![endif]-->'
        "<!-- {{unsubscribe}} -->"
    ) == (
        f"<!--[if mso]><p>{LINK}</p><![endif]-->"
        f"<!--[if !mso]><!--><p>{LINK}</p><!--<![endif]-->"
        f"<!--[if (gte mso 9)|(IE)]>{LINK}<![endif]-->"
        "<!-- {{{RESEND_UNSUBSCRIBE_URL}}} -->"
    )


@pytest.mark.parametrize(
    "body",
    [
        "<a href='{{unsubscribe}}' title='it's'>x</a>",
        '<a href="{{unsubscribe}}>x</a>',
        "<p>{{unsubscribe}}</p><!-- {{unsubscribe}}",
        "<p>{{unsubscribe}}</p><p ",
    ],
)
def test_a_tag_or_comment_with_no_end_does_not_get_a_link_written_into_it(body: str) -> None:
    sent = map_unsubscribe(body)
    assert '="<a ' not in sent and "='<a " not in sent and "<!-- <a " not in sent
    assert sent.count("RESEND_UNSUBSCRIBE_URL") == body.count("unsubscribe")


@pytest.mark.parametrize(
    "unit",
    ["<a ", '<a "', "<a '\"", "<!--", "<!--[if ", "<html ", "<a href=", "<a>"],
)
def test_the_time_for_the_mapping_is_in_proportion_to_the_length_of_the_body(unit: str) -> None:
    """The mapping runs in the worker. A body of many tags with no end must not hold it: each
    of these took minutes when each `<` was read again to the end of the body."""
    body = unit * 50_000 + "<p>{{unsubscribe}}</p>"
    started = time.perf_counter()
    assert "RESEND_UNSUBSCRIBE_URL" in map_unsubscribe(body)
    assert time.perf_counter() - started < 5


@pytest.mark.parametrize(
    "body",
    [
        "<p>{{unsubscribe}}</p>",
        '<p><a href="{{unsubscribe}}">Unsubscribe</a></p>',
        '<p><a href="{{unsubscribe}}">{{unsubscribe}}</a></p>',
        "<p>{{unsubscribe}}</p><!-- {{unsubscribe}} --><p>{{ unsubscribe }}</p>",
    ],
)
def test_the_merge_tag_is_never_in_the_text_that_the_recipient_sees(body: str) -> None:
    sent = map_unsubscribe(body)
    text = "".join(email._TAG.split(sent)[::2])
    assert "RESEND_UNSUBSCRIBE_URL" not in text and "unsubscribe}}" not in sent


@pytest.mark.parametrize(
    ("opening", "text"),
    [
        ('<html lang="en">', "Unsubscribe"),
        ('<html lang="es">', "Cancelar la suscripción"),
        ("<HTML class='x' LANG='es-ES'>", "Cancelar la suscripción"),
        ('<html lang="de">', "Unsubscribe"),
        ("<html>", "Unsubscribe"),
        ("", "Unsubscribe"),
        # Only the `lang` attribute of the `html` element gives the language.
        ('<html data-lang="es" lang="en">', "Unsubscribe"),
        ('<html data-lang="es">', "Unsubscribe"),
        ('<!-- <html lang="es"> --><html lang="en">', "Unsubscribe"),
    ],
)
def test_the_text_of_the_link_is_in_the_language_of_the_body(opening: str, text: str) -> None:
    body = f"<!DOCTYPE html>{opening}<body><p>{{{{unsubscribe}}}}</p></body>"
    assert map_unsubscribe(body) == (
        f'<!DOCTYPE html>{opening}<body><p><a href="{{{{{{RESEND_UNSUBSCRIBE_URL}}}}}}">'
        f"{text}</a></p></body>"
    )


@pytest.mark.parametrize(
    "body",
    [
        "<p>No placeholder at all</p>",
        "<p>{{{contact.first_name|there}}}</p>",
        "<p>{{unsubscribed}} {{ Unsubscribe }} {unsubscribe}</p>",
        "<p>{{{unsubscribe}}}</p>",
    ],
)
def test_nothing_but_the_placeholder_is_changed(body: str) -> None:
    assert map_unsubscribe(body) == body


def test_the_mapping_changes_only_the_placeholder_inside_a_larger_body() -> None:
    before, after = "<h1>Jazz & blues — €12</h1>\n<p>", "</p>\n<!-- {{ other }} -->"
    assert map_unsubscribe(before + "{{unsubscribe}}" + after) == before + LINK + after


@pytest.mark.parametrize(
    ("error", "rejected"),
    [
        ("missing_api_key", True),
        ("restricted_api_key_send_only", True),
        ("restricted_api_key", True),
        ("suspended_api_key", True),
        ("invalid_permission", True),
        # A 403 that says nothing about the key.
        ("domain_not_verified", False),
        ("contacts_quota", False),
        ("validation_error", False),
        ("not_found", False),
        ("rate_limit_exceeded", False),
        ("monthly_quota_exceeded", False),
        ("application_error", False),
    ],
)
def test_which_recorded_errors_mean_the_key_was_rejected(error: str, rejected: bool) -> None:
    recorded = fake_resend.ERRORS[error]
    assert email._key_rejected(recorded["statusCode"], recorded["name"]) is rejected


def test_a_403_with_no_error_name_is_an_invalid_key() -> None:
    # Resend's response-code table: "403 — The API key used was invalid."
    assert email._key_rejected(403, "") is True
    assert email._key_rejected(400, "") is False
    assert email._key_rejected(500, "") is False


def test_only_counts_are_asked_for_never_rates_or_recipients() -> None:
    assert not [name for name in email.METRICS if name.endswith("_rate")]
    assert set(email.METRICS) <= {
        "sent", "delivered", "bounced", "complained", "unsubscribed",
        "opened", "unique_opened", "clicked", "unique_clicked",
    }  # fmt: skip


# --- The broadcast name ------------------------------------------------------------------------


def _request(item_id: uuid.UUID, idempotency_key: str) -> PublishRequest:
    return PublishRequest(
        item_id=item_id,
        campaign_id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        kind=ItemKind.EMAIL,
        platform=None,
        variant=None,
        content=VALID,
        content_hash="",
        idempotency_key=idempotency_key,
        host_event_ref="event-1",
        event={},
        email_list_id="aud_123",
    )


def test_the_broadcast_name_of_a_real_idempotency_key_is_in_resends_limit() -> None:
    """Regression for issue #47. Resend refused each broadcast with a 422: the name held the
    full key of the pipeline, 83 characters, and the limit is 70."""
    assert email.BROADCAST_NAME_MAX_LENGTH == 70
    item, version = CampaignItem(id=uuid.uuid4()), ContentVersion(id=uuid.uuid4())
    key = pipeline._idempotency_key(item, version)
    # The fault: the key alone is longer than the limit permits after the prefix.
    assert len(f"promo-tor {key}") > email.BROADCAST_NAME_MAX_LENGTH

    name = broadcast_name(_request(item.id, key))

    assert len(name) <= email.BROADCAST_NAME_MAX_LENGTH
    # Staff can find the item from the name, and tell two content versions apart.
    assert name == f"promo-tor {item.id} {hashlib.sha256(key.encode()).hexdigest()[:8]}"
    other = pipeline._idempotency_key(item, ContentVersion(id=uuid.uuid4()))
    assert broadcast_name(_request(item.id, other)) != name


def test_the_broadcast_name_is_in_the_limit_for_a_key_of_any_length() -> None:
    name = broadcast_name(_request(uuid.uuid4(), "k" * 500))
    assert len(name) <= email.BROADCAST_NAME_MAX_LENGTH
