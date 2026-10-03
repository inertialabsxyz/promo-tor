"""EV-8 — Channel constraints, on the X channel.

A post goes to X only if it is within X's limit of 280 weighted characters — checked at approval
and again before publishing (architecture §11). What X receives is the approved text, exactly:
X posts are text only, and the adapter applies no mapping to them (architecture §5, §19).
"""

import json
import unicodedata
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.promokit import FakePromoKit
from tests.fakes.x import CREATE, FakeX
from tests.helpers import Org, get_item
from tests.scheduling import approve_and_publish_now, tick
from tests.xposting import connect_x, edit_text, post_due, x_item, x_settings, x_transport

from promotor import hashing
from promotor.config import Settings
from promotor.db.models import Approval, ContentVersion
from promotor.db.session import session_scope
from promotor.runtime import Runtime

URL = "https://centre.example/events/midsummer-jazz-night-1a2b3c4d/index.html?utm_source=x"


@pytest.fixture
def x(clock: FakeClock) -> FakeX:
    return FakeX(clock)


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return x_settings(settings)


@pytest.fixture
def transport(promokit: FakePromoKit, host: FakeHost, x: FakeX) -> httpx.MockTransport:
    return x_transport(promokit, host, x)


async def _approve(client: httpx.AsyncClient, org: Org, item: dict[str, Any]) -> httpx.Response:
    return await client.post(
        f"/v1/items/{item['id']}/approve",
        json={"content_hash": item["content_hash"], "facts_version": item["facts_version"]},
        headers=org.headers,
    )


# --- The limit is enforced -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "length"),
    [
        ("a" * 281, 281),
        # 281 characters is not the test: 141 characters that weigh 2 each are over too.
        ("日" * 141, 282),
        ("🎷" * 141, 282),
        # A URL weighs 23 whatever its length — and no less.
        ("a" * 258 + URL, 281),
        ("Jazz night! " * 24, 288),
    ],
)
async def test_over_length_text_is_rejected_at_approval_and_never_reaches_x(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    x: FakeX,
    text: str,
    length: int,
) -> None:
    await connect_x(client, org, x)
    post = x_item(campaign)
    edited = await edit_text(client, org, post["id"], text)
    assert edited.status_code == 200, edited.text

    response = await _approve(client, org, edited.json())

    assert response.status_code == 409
    assert response.json()["error"] == "constraint_violation"
    [violation] = response.json()["details"]
    assert violation["code"] == "text_too_long"
    assert violation["message"] == f"the post is {length} weighted characters; X allows 280"
    # Unapproved, it cannot be scheduled into the pipeline, and nothing reaches X's API.
    assert (await get_item(client, org, post["id"]))["status"] == "draft"
    await tick(rt)
    assert x.of(CREATE) == []
    assert x.posts == []


async def test_a_post_with_no_text_cannot_be_approved(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], x: FakeX
) -> None:
    await connect_x(client, org, x)
    post = x_item(campaign)
    edited = await edit_text(client, org, post["id"], "  \n ")
    assert edited.status_code == 200, edited.text

    response = await _approve(client, org, edited.json())

    assert response.status_code == 409
    assert [violation["code"] for violation in response.json()["details"]] == ["text_missing"]
    await tick(rt)
    assert x.of(CREATE) == []


async def test_text_that_slipped_past_approval_is_stopped_at_the_publish_gate(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], x: FakeX
) -> None:
    """The limit is checked again before publishing. To get over-length text approved at all,
    this writes it behind the API's back — with a matching hash, so only the limit stops it."""
    await connect_x(client, org, x)
    post = await post_due(client, org, campaign)
    bad = {"text": "a" * 281}
    async with session_scope(rt.sessionmaker) as session:
        version = await session.get_one(ContentVersion, uuid.UUID(post["current_version_id"]))
        approval = await session.scalar(
            select(Approval).where(Approval.version_id == version.id, Approval.voided_at.is_(None))
        )
        assert approval is not None
        version.content = bad
        version.content_hash = approval.content_hash = hashing.content_hash(bad)

    await tick(rt)

    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "constraint_violation")
    assert "text_too_long" in item["failure_detail"]
    assert x.of(CREATE) == []


# --- What is sent is what was approved -----------------------------------------------------------


TEXTS = [
    "a" * 280,
    "日" * 140,
    "a" * 257 + URL,
    "Midsummer Jazz Night — one night only 🎷\n\nFri 19:30 · The Courtyard · €12\n" + URL,
    "R&B <live> & “soul” — 100% > the rest; #jazz @thecentre",
    "  spaced   out \t text\r\nwith a trailing line\n",
    "Fáilte! café 👨‍👩‍👧‍👦 🇮🇪 ❤️",
]


@pytest.mark.parametrize("text", TEXTS)
async def test_the_text_sent_is_the_approved_text(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    x: FakeX,
    text: str,
) -> None:
    await connect_x(client, org, x)
    approved = await post_due(client, org, campaign, text=text)

    await tick(rt)

    assert (await get_item(client, org, approved["id"]))["status"] == "published"
    [create] = x.of(CREATE)
    assert create.body is not None
    # The request carries the text and nothing else: no media, poll, reply or setting that staff
    # did not approve.
    assert set(create.body) == {"text"}
    # Exactly what staff approved — nothing trimmed, shortened, appended or rewritten. (The
    # API stores text in Unicode's composed form, NFC; that stored text is what is approved.)
    assert create.body["text"] == approved["content"]["text"] == unicodedata.normalize("NFC", text)
    assert json.loads(create.raw) == {"text": approved["content"]["text"]}
    # … and it hashes to the approved hash (EV-2).
    assert hashing.content_hash({"text": create.body["text"]}) == approved["content_hash"]
    assert x.sent_texts == [approved["content"]["text"]]


async def test_an_edit_after_approval_is_not_what_x_receives_until_it_is_approved(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], x: FakeX
) -> None:
    await connect_x(client, org, x)
    post = await post_due(client, org, campaign)
    edited = await edit_text(client, org, post["id"], "A new line nobody approved")
    assert edited.status_code == 200

    await tick(rt)
    assert x.of(CREATE) == []

    approved = await approve_and_publish_now(client, org, edited.json())
    await tick(rt)
    assert x.sent_texts == [approved["content"]["text"]] == ["A new line nobody approved"]
