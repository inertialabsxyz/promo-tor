"""EV-8 — Channel constraints, on the Instagram channel.

A post goes to Instagram only if its caption is within Instagram's limits and its poster converts
to a JPEG within Instagram's aspect-ratio range — checked at approval and again before publishing
(architecture §11). What Instagram receives is a JPEG at a public URL, derived from the approved
poster hash, and the approved text as the caption — exactly (FR-9, FR-11).
"""

import io
import json
import unicodedata
import uuid
from typing import Any

import httpx
import pytest
from PIL import Image
from sqlalchemy import select
from tests.fakes.asset_store import FakeAssetStore
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.instagram import CREATE, FakeInstagram
from tests.fakes.promokit import FakePromoKit
from tests.helpers import Org, get_item
from tests.instagramming import (
    connect_instagram,
    edit_text,
    instagram_item,
    instagram_settings,
    instagram_transport,
    install_instagram_store,
    png,
    post_due,
    use_poster,
)
from tests.scheduling import approve_and_publish_now, tick

from promotor import hashing
from promotor.channels import instagram as channel
from promotor.config import Settings
from promotor.db.models import Approval, ContentVersion
from promotor.db.session import session_scope
from promotor.hosting import poster
from promotor.runtime import Runtime


@pytest.fixture
def instagram(clock: FakeClock) -> FakeInstagram:
    return FakeInstagram(clock)


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return instagram_settings(settings)


@pytest.fixture
def transport(
    promokit: FakePromoKit, host: FakeHost, instagram: FakeInstagram
) -> httpx.MockTransport:
    return instagram_transport(promokit, host, instagram)


@pytest.fixture
def store(rt: Runtime, instagram: FakeInstagram) -> FakeAssetStore:
    return install_instagram_store(rt, instagram)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(channel, "STATUS_POLL_INTERVAL_SECONDS", 0)


async def _approve(client: httpx.AsyncClient, org: Org, item: dict[str, Any]) -> httpx.Response:
    return await client.post(
        f"/v1/items/{item['id']}/approve",
        json={"content_hash": item["content_hash"], "facts_version": item["facts_version"]},
        headers=org.headers,
    )


async def _campaign(client: httpx.AsyncClient, org: Org, event: dict[str, Any]) -> dict[str, Any]:
    response = await client.post("/v1/campaigns", json={"event": event}, headers=org.headers)
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


# --- The caption limits are enforced -------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "code", "message"),
    [
        (
            "a" * 2201,
            "text_too_long",
            "the caption is 2201 characters; Instagram allows 2200",
        ),
        # An emoji outside the basic plane counts as 2, so 1,101 of them are over.
        (
            "🎷" * 1101,
            "text_too_long",
            "the caption is 2202 characters; Instagram allows 2200",
        ),
        (
            "Jazz night " + " ".join(f"#tag{n}" for n in range(31)),
            "too_many_hashtags",
            "the caption has 31 hashtags; Instagram allows 30",
        ),
        (
            "With " + " ".join(f"@player{n}" for n in range(21)),
            "too_many_mentions",
            "the caption has 21 @ mentions; Instagram allows 20",
        ),
    ],
)
async def test_a_caption_over_a_limit_is_rejected_at_approval_and_never_reaches_instagram(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    instagram: FakeInstagram,
    store: FakeAssetStore,
    text: str,
    code: str,
    message: str,
) -> None:
    await connect_instagram(client, org, instagram)
    post = instagram_item(campaign)
    edited = await edit_text(client, org, post["id"], text)
    assert edited.status_code == 200, edited.text

    response = await _approve(client, org, edited.json())

    assert response.status_code == 409
    assert response.json()["error"] == "constraint_violation"
    [violation] = response.json()["details"]
    assert (violation["code"], violation["message"]) == (code, message)
    # Unapproved, it cannot be scheduled into the pipeline, and nothing reaches Instagram.
    assert (await get_item(client, org, post["id"]))["status"] == "draft"
    await tick(rt)
    assert instagram.of(CREATE) == []
    assert instagram.containers == {} and instagram.posts == []
    assert store.puts == []


async def test_a_caption_at_every_limit_is_accepted(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    instagram: FakeInstagram,
    store: FakeAssetStore,
) -> None:
    tags = " ".join(f"#tag{n}" for n in range(30))
    mentions = " ".join(f"@player{n}" for n in range(20))
    text = f"{tags} {mentions} "
    text += "a" * (2200 - len(text))
    await connect_instagram(client, org, instagram)

    approved = await post_due(client, org, campaign, text=text)
    await tick(rt)

    assert (await get_item(client, org, approved["id"]))["status"] == "published"
    assert instagram.posts[0]["caption"] == text


async def test_a_post_with_no_caption_cannot_be_approved(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    instagram: FakeInstagram,
    store: FakeAssetStore,
) -> None:
    await connect_instagram(client, org, instagram)
    post = instagram_item(campaign)
    edited = await edit_text(client, org, post["id"], "  \n ")
    assert edited.status_code == 200, edited.text

    response = await _approve(client, org, edited.json())

    assert response.status_code == 409
    assert [violation["code"] for violation in response.json()["details"]] == ["text_missing"]
    await tick(rt)
    assert instagram.of(CREATE) == []


# --- The poster limits are enforced --------------------------------------------------------------


@pytest.mark.parametrize(
    ("width", "height"),
    [
        # Taller than 4:5.
        (799, 1000),
        (1080, 1920),
        # Wider than 1.91:1.
        (1920, 1000),
        (1911, 1000),
    ],
)
async def test_a_poster_outside_the_aspect_ratio_range_is_rejected_at_approval(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    event: dict[str, Any],
    promokit: FakePromoKit,
    instagram: FakeInstagram,
    store: FakeAssetStore,
    width: int,
    height: int,
) -> None:
    use_poster(promokit, png(width, height))
    campaign = await _campaign(client, org, event)
    await connect_instagram(client, org, instagram)
    post = instagram_item(campaign)

    response = await _approve(client, org, post)

    assert response.status_code == 409
    assert response.json()["error"] == "constraint_violation"
    [violation] = response.json()["details"]
    assert violation["code"] == "poster_aspect_ratio"
    assert violation["message"] == (
        f"the poster is {width}x{height}; Instagram allows an aspect ratio from 4:5 to 1.91:1"
    )
    assert violation["field"] == "poster_sha256"
    await tick(rt)
    assert instagram.of(CREATE) == []
    assert store.puts == []


@pytest.mark.parametrize(
    ("width", "height"), [(800, 1000), (1080, 1350), (1080, 1080), (1910, 1000), (1080, 566)]
)
async def test_a_poster_inside_the_aspect_ratio_range_is_published(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    event: dict[str, Any],
    promokit: FakePromoKit,
    instagram: FakeInstagram,
    store: FakeAssetStore,
    width: int,
    height: int,
) -> None:
    use_poster(promokit, png(width, height))
    campaign = await _campaign(client, org, event)
    await connect_instagram(client, org, instagram)

    post = await post_due(client, org, campaign)
    await tick(rt)

    assert (await get_item(client, org, post["id"]))["status"] == "published"
    with Image.open(io.BytesIO(instagram.posts[0]["image"])) as image:
        assert (image.format, image.size) == ("JPEG", (width, height))


async def test_a_post_without_a_poster_cannot_be_approved(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    event: dict[str, Any],
    promokit: FakePromoKit,
    instagram: FakeInstagram,
    store: FakeAssetStore,
) -> None:
    """Instagram has no text-only post. An Instagram item whose campaign has no poster cannot
    be published, so it cannot be approved."""
    promokit.asset_errors["poster"] = "the image model is unavailable"
    campaign = await _campaign(client, org, event)
    await connect_instagram(client, org, instagram)
    post = instagram_item(campaign)
    assert post["content"]["poster_sha256"] is None

    response = await _approve(client, org, post)

    assert response.status_code == 409
    [violation] = response.json()["details"]
    assert (violation["code"], violation["field"]) == ("poster_missing", "poster_sha256")
    await tick(rt)
    assert instagram.of(CREATE) == []


async def test_content_that_slipped_past_approval_is_stopped_at_the_publish_gate(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    instagram: FakeInstagram,
    store: FakeAssetStore,
) -> None:
    """The limits are checked again before publishing. To get an over-length caption approved
    at all, this writes it behind the API's back — with a matching hash, so only the limit
    stops it."""
    await connect_instagram(client, org, instagram)
    post = await post_due(client, org, campaign)
    bad = {"text": "a" * 2201, "poster_sha256": post["content"]["poster_sha256"]}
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
    assert instagram.of(CREATE) == []
    assert store.puts == []


# --- What is sent is what was approved -----------------------------------------------------------


CAPTIONS = [
    "a" * 2200,
    "Midsummer Jazz Night — one night only 🎷\n\nFri 19:30 · The Courtyard · €12\n#jazz #live",
    "R&B <live> & “soul” — 100% > the rest; #jazz @thecentre https://centre.example/e?a=1&b=2",
    "  spaced   out \t text\r\nwith a trailing line\n",
    "Fáilte! café 👨‍👩‍👧‍👦 🇮🇪 ❤️",
]


@pytest.mark.parametrize("text", CAPTIONS)
async def test_instagram_receives_a_public_jpeg_of_the_approved_poster_and_the_approved_text(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    event: dict[str, Any],
    promokit: FakePromoKit,
    instagram: FakeInstagram,
    store: FakeAssetStore,
    text: str,
) -> None:
    # A poster with transparency, as promo-kit can make one: PNG in, JPEG out.
    original = png(1080, 1350, colour=(20, 90, 160, 128))
    use_poster(promokit, original)
    campaign = await _campaign(client, org, event)
    await connect_instagram(client, org, instagram)
    approved = await post_due(client, org, campaign, text=text)
    approved_sha = approved["content"]["poster_sha256"]
    assert approved_sha == hashing.sha256_hex(original)

    await tick(rt)

    assert (await get_item(client, org, approved["id"]))["status"] == "published"
    [create] = instagram.of(CREATE)
    assert create.body is not None
    # The request carries the image URL and the caption and nothing else: no tags, location,
    # collaborators or setting that staff did not approve.
    assert set(create.body) == {"image_url", "caption"}

    # The caption is exactly what staff approved — nothing trimmed, shortened, appended or
    # rewritten. (The API stores text in Unicode's composed form, NFC; that stored text is what
    # is approved.)
    assert create.body["caption"] == approved["content"]["text"]
    assert create.body["caption"] == unicodedata.normalize("NFC", text)
    assert json.loads(create.raw)["caption"] == approved["content"]["text"]
    assert channel.caption_length(create.body["caption"]) <= 2200

    # The image is at a public URL of the asset store, under the approved poster's hash …
    key = f"posters/{approved_sha}.jpg"
    assert create.body["image_url"] == f"https://assets.test/{key}"
    assert create.body["image_url"].startswith("https://")
    # … and what is public there is a JPEG, derived from the approved poster and nothing else.
    served = store.objects[key]
    assert served.content_type == "image/jpeg"
    assert served.data.startswith(b"\xff\xd8\xff")
    assert served.data == poster.to_jpeg(original)
    with Image.open(io.BytesIO(served.data)) as image:
        assert (image.format, image.mode, image.size) == ("JPEG", "RGB", (1080, 1350))
    # Instagram downloaded exactly those bytes for the post.
    [published] = instagram.posts
    assert published["image"] == served.data
    assert published["caption"] == approved["content"]["text"]

    # What was sent hashes to the approved hash (EV-2).
    sent = {"text": create.body["caption"], "poster_sha256": approved_sha}
    assert hashing.content_hash(sent) == approved["content_hash"]


async def test_a_new_poster_is_not_what_instagram_receives_until_it_is_approved(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    instagram: FakeInstagram,
    store: FakeAssetStore,
) -> None:
    await connect_instagram(client, org, instagram)
    post = await post_due(client, org, campaign)
    # A new caption nobody approved: the approval is void (EV-3), and nothing goes out.
    edited = await edit_text(client, org, post["id"], "A new line nobody approved")
    assert edited.status_code == 200

    await tick(rt)
    assert instagram.of(CREATE) == []

    approved = await approve_and_publish_now(client, org, edited.json())
    await tick(rt)
    [published] = instagram.posts
    assert published["caption"] == approved["content"]["text"] == "A new line nobody approved"
    assert published["image_url"].endswith(f"{approved['content']['poster_sha256']}.jpg")
