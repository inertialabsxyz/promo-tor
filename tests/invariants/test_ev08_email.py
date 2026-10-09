"""EV-8 — Channel constraints, on the email channel.

An email is sent only with a subject, a body and promo-kit's unsubscribe placeholder — checked
at approval and again before publishing (architecture §11). What Resend receives is the approved
content with one fixed change: the placeholder becomes Resend's unsubscribe merge tag (D5,
architecture §5). In an `href` it becomes the merge tag; in the text it becomes a short link to
the merge tag, so the recipient never sees the address. Nothing else is added, removed or
rewritten.
"""

import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from tests.emailing import (
    FROM_ADDRESS,
    MERGE_TAG,
    UNSUBSCRIBE_LINK,
    connect_email,
    resend_transport,
)
from tests.fakes.host import FakeHost
from tests.fakes.promokit import FakePromoKit
from tests.fakes.resend import CREATE, FakeResend
from tests.helpers import Org, find_item, get_item
from tests.scheduling import approve_and_publish_now, tick

from promotor import hashing
from promotor.channels.email import BROADCAST_NAME_MAX_LENGTH
from promotor.db.models import Approval, ContentVersion
from promotor.db.session import session_scope
from promotor.runtime import Runtime

PLACEHOLDER = "{{unsubscribe}}"


@pytest.fixture
def resend() -> FakeResend:
    return FakeResend()


@pytest.fixture
def transport(promokit: FakePromoKit, host: FakeHost, resend: FakeResend) -> httpx.MockTransport:
    return resend_transport(promokit, host, resend)


async def _edit(
    client: httpx.AsyncClient, org: Org, item_id: str, content: dict[str, Any]
) -> httpx.Response:
    return await client.put(
        f"/v1/items/{item_id}/content", json={"content": content}, headers=org.headers
    )


async def _approve(client: httpx.AsyncClient, org: Org, item: dict[str, Any]) -> httpx.Response:
    return await client.post(
        f"/v1/items/{item['id']}/approve",
        json={"content_hash": item["content_hash"], "facts_version": item["facts_version"]},
        headers=org.headers,
    )


# --- Constraints are enforced ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "code"),
    [
        ({"subject": "Jazz Night", "body_html": "<p>Come along.</p>"}, "unsubscribe_missing"),
        ({"subject": "Jazz Night", "body_html": "<p>{{{unsubscribe}}}</p>"}, "unsubscribe_missing"),
        ({"subject": "Jazz Night", "body_html": f"<p>{MERGE_TAG}</p>"}, "unsubscribe_missing"),
        ({"subject": "   ", "body_html": f"<p>{PLACEHOLDER}</p>"}, "subject_missing"),
        ({"subject": "Jazz Night", "body_html": "  \n "}, "body_missing"),
    ],
)
async def test_an_email_that_breaks_a_constraint_cannot_be_approved_so_is_never_sent(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    resend: FakeResend,
    content: dict[str, Any],
    code: str,
) -> None:
    await connect_email(client, org)
    email = find_item(campaign, "email")
    edited = await _edit(client, org, email["id"], content)
    assert edited.status_code == 200, edited.text

    response = await _approve(client, org, edited.json())

    assert response.status_code == 409
    assert response.json()["error"] == "constraint_violation"
    assert [violation["code"] for violation in response.json()["details"]] == [code]
    # Unapproved, it cannot be scheduled into the pipeline, and nothing reaches Resend.
    assert (await get_item(client, org, email["id"]))["status"] == "draft"
    await tick(rt)
    assert resend.calls == []


async def test_content_that_slipped_past_approval_is_stopped_at_the_publish_gate(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    resend: FakeResend,
) -> None:
    """The constraint is checked again before publishing. To get such content approved at all,
    this writes it behind the API's back — with a matching hash, so only the constraint stops
    it."""
    await connect_email(client, org)
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    bad = {"subject": "Jazz Night", "body_html": "<p>No unsubscribe link</p>"}
    async with session_scope(rt.sessionmaker) as session:
        version = await session.get_one(ContentVersion, uuid.UUID(email["current_version_id"]))
        approval = await session.scalar(
            select(Approval).where(Approval.version_id == version.id, Approval.voided_at.is_(None))
        )
        assert approval is not None
        version.content = bad
        version.content_hash = approval.content_hash = hashing.content_hash(bad)

    await tick(rt)

    item = await get_item(client, org, email["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "constraint_violation")
    assert "unsubscribe_missing" in item["failure_detail"]
    assert resend.calls == []


# --- What is sent is what was approved --------------------------------------------------------


# Each approved body, and what Resend must receive for it.
BODIES = [
    # In an `href`: the merge tag, and the text of the link that staff approved.
    (
        "<h1>Jazz &amp; blues — €12</h1>\n<p>Doors 19:30.</p>\n"
        f'<p><a href="{PLACEHOLDER}">Leave this list</a></p>',
        "<h1>Jazz &amp; blues — €12</h1>\n<p>Doors 19:30.</p>\n"
        f'<p><a href="{MERGE_TAG}">Leave this list</a></p>',
    ),
    (
        f"<p>{PLACEHOLDER}</p><p>…and again: {{{{ unsubscribe }}}}</p>",
        f"<p>{UNSUBSCRIBE_LINK}</p><p>…and again: {UNSUBSCRIBE_LINK}</p>",
    ),
    (
        f"<p>Hi {{{{{{contact.first_name|there}}}}}}, {{{{other}}}} — {PLACEHOLDER}</p>"
        "<!-- note -->",
        f"<p>Hi {{{{{{contact.first_name|there}}}}}}, {{{{other}}}} — {UNSUBSCRIBE_LINK}</p>"
        "<!-- note -->",
    ),
    (
        f"<p>  spaced   out  </p>\r\n\t<p>{PLACEHOLDER}</p>\n\n",
        f"<p>  spaced   out  </p>\r\n\t<p>{UNSUBSCRIBE_LINK}</p>\n\n",
    ),
    # As promo-kit's template writes it (issue #50): the placeholder is the text of a paragraph.
    (
        '<!DOCTYPE html>\n<html lang="en"><body><p>You opted in to updates.</p>'
        f'<p style="margin: 8px 0 0 0;">{PLACEHOLDER}</p></body></html>',
        '<!DOCTYPE html>\n<html lang="en"><body><p>You opted in to updates.</p>'
        f'<p style="margin: 8px 0 0 0;">{UNSUBSCRIBE_LINK}</p></body></html>',
    ),
    # The text of the link is in the language of the body.
    (
        f'<html lang="es"><body><p>Jazz esta noche.</p><p>{PLACEHOLDER}</p></body></html>',
        '<html lang="es"><body><p>Jazz esta noche.</p>'
        f'<p><a href="{MERGE_TAG}">Cancelar la suscripción</a></p></body></html>',
    ),
    # A named anchor is not a link, and Outlook shows what is in a conditional comment: the
    # placeholder becomes the short link in each of them.
    (
        f'<a name="top"><p>Jazz.</p><!--[if mso]><p>{PLACEHOLDER}</p><![endif]-->'
        f"<!--[if !mso]><!--><p>{PLACEHOLDER}</p><!--<![endif]-->",
        f'<a name="top"><p>Jazz.</p><!--[if mso]><p>{UNSUBSCRIBE_LINK}</p><![endif]-->'
        f"<!--[if !mso]><!--><p>{UNSUBSCRIBE_LINK}</p><!--<![endif]-->",
    ),
]


@pytest.mark.parametrize(("body_html", "expected"), BODIES)
async def test_the_body_sent_is_the_approved_body_with_only_the_unsubscribe_mapping_applied(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    resend: FakeResend,
    body_html: str,
    expected: str,
) -> None:
    await connect_email(client, org)
    email = find_item(campaign, "email")
    subject = "  Midsummer Jazz Night — one night only  "
    edited = await _edit(client, org, email["id"], {"subject": subject, "body_html": body_html})
    assert edited.status_code == 200, edited.text
    approved = await approve_and_publish_now(client, org, edited.json())

    await tick(rt)

    assert (await get_item(client, org, email["id"]))["status"] == "published"
    [create] = resend.of(CREATE)
    assert create.body is not None
    sent = create.body["html"]
    # No placeholder is left for a recipient to see, and each became the merge tag …
    assert "unsubscribe }}" not in sent and PLACEHOLDER not in sent
    assert sent.count(MERGE_TAG) == body_html.count("unsubscribe")
    # … which is only in an `href`: the recipient sees a short link, never the address …
    assert sent.count(f'href="{MERGE_TAG}"') == sent.count(MERGE_TAG)
    # … and nothing else in the body is different, byte for byte.
    assert sent == expected
    # The subject is sent exactly as approved.
    assert create.body["subject"] == subject == approved["content"]["subject"]
    # The mapping is made at the send: the approved content, and thus its hash, do not change.
    assert approved["content"]["body_html"] == body_html
    assert (
        hashing.content_hash({"subject": subject, "body_html": body_html})
        == approved["content_hash"]
    )
    [delivery] = resend.deliveries
    assert (delivery["subject"], delivery["html"]) == (subject, sent)


async def test_the_request_carries_the_approved_content_the_list_and_the_sender_and_no_more(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    resend: FakeResend,
) -> None:
    await connect_email(client, org)
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)

    [create] = resend.of(CREATE)
    assert create.body is not None
    # No `text`, `reply_to`, `topic_id`, `scheduled_at` or `send`: nothing staff did not approve
    # is added, and the send is a separate, checkpointed step.
    assert set(create.body) == {"segment_id", "from", "subject", "html", "name"}
    assert create.body["segment_id"] == campaign["email_list_id"]
    assert create.body["from"] == FROM_ADDRESS
    assert create.body["subject"] == email["content"]["subject"]
    assert create.body["html"] == email["content"]["body_html"].replace(
        PLACEHOLDER, UNSUBSCRIBE_LINK
    )
    # The name is a label for staff. Resend refuses a name longer than 70 characters (issue #47).
    assert create.body["name"].startswith(f"promo-tor {email['id']} ")
    assert len(create.body["name"]) <= BROADCAST_NAME_MAX_LENGTH == 70
