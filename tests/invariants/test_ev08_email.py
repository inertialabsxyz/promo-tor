"""EV-8 — Channel constraints, on the email channel.

An email is sent only with a subject, a body and promo-kit's unsubscribe placeholder — checked
at approval and again before publishing (architecture §11). What Resend receives is the approved
content with one fixed change: the placeholder becomes Resend's unsubscribe merge tag (D5,
architecture §5). Nothing else is added, removed or rewritten.
"""

import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from tests.emailing import FROM_ADDRESS, MERGE_TAG, connect_email, resend_transport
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


BODIES = [
    "<h1>Jazz &amp; blues — €12</h1>\n<p>Doors 19:30.</p>\n"
    f'<p><a href="{PLACEHOLDER}">Unsubscribe</a></p>',
    f"<p>{PLACEHOLDER}</p><p>…and again: {{{{ unsubscribe }}}}</p>",
    f"<p>Hi {{{{{{contact.first_name|there}}}}}}, {{{{other}}}} — {PLACEHOLDER}</p><!-- note -->",
    f"<p>  spaced   out  </p>\r\n\t<p>{PLACEHOLDER}</p>\n\n",
]


@pytest.mark.parametrize("body_html", BODIES)
async def test_the_body_sent_is_the_approved_body_with_only_the_unsubscribe_mapping_applied(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    resend: FakeResend,
    body_html: str,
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
    # … and undoing that one mapping gives back the approved body, byte for byte.
    restored = sent.replace(MERGE_TAG, PLACEHOLDER)
    normalised = body_html.replace("{{ unsubscribe }}", PLACEHOLDER)
    assert restored == normalised
    # The subject is sent exactly as approved.
    assert create.body["subject"] == subject == approved["content"]["subject"]
    # For a body that used the placeholder as promo-kit writes it, that is the approved hash.
    if body_html == normalised:
        assert (
            hashing.content_hash({"subject": create.body["subject"], "body_html": restored})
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
    assert create.body["html"] == email["content"]["body_html"].replace(PLACEHOLDER, MERGE_TAG)
    # The name is a label for staff. Resend refuses a name longer than 70 characters (issue #47).
    assert create.body["name"].startswith(f"promo-tor {email['id']} ")
    assert len(create.body["name"]) <= BROADCAST_NAME_MAX_LENGTH == 70
