"""The promo-kit client against the fake (architecture §9). The real service is never called."""

import httpx
import pytest
from tests.fakes import promokit as fake
from tests.fakes.promokit import FakePromoKit

from promotor import hashing
from promotor.promokit.client import (
    EmailAsset,
    PosterAsset,
    PosterDownloadError,
    PromoKitClient,
    PromoKitRejected,
    PromoKitUnavailable,
    SocialAsset,
)
from promotor.schemas.enums import AssetName

EVENT = {
    "title": "Jazz Night",
    "description": "Live jazz.",
    "eventDate": "2026-12-01T19:30:00+01:00",
    "venue": None,
    "host_event_ref": "evt-1",
}


@pytest.fixture
def promokit() -> FakePromoKit:
    return FakePromoKit()


@pytest.fixture
def client(promokit: FakePromoKit) -> PromoKitClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(promokit.handle))
    return PromoKitClient(
        http, base_url=fake.BASE_URL + "/", api_key=fake.API_KEY, timeout_seconds=5
    )


async def test_generate_posts_the_event_and_options(
    client: PromoKitClient, promokit: FakePromoKit
) -> None:
    kit = await client.generate(EVENT, platforms=["x"], brand_voice_examples=["past post"])
    [(path, body)] = promokit.requests
    assert path == "/promokit"
    # Only promo-kit's own fields are sent, and unset optionals are left out.
    assert body["event"] == {
        "title": "Jazz Night",
        "description": "Live jazz.",
        "eventDate": "2026-12-01T19:30:00+01:00",
    }
    assert body["options"] == {"platforms": ["x"], "brandVoiceExamples": ["past post"]}
    assert kit.assets.email.status == "ok"
    assert [(v.variant, v.platform) for v in kit.assets.social.variants] == [
        ("announce", "x"),
        ("mid", "x"),
        ("lastcall", "x"),
    ]


async def test_per_asset_error_is_returned_not_raised(
    client: PromoKitClient, promokit: FakePromoKit
) -> None:
    promokit.asset_errors = {"email": "provider timeout"}
    kit = await client.generate(EVENT, platforms=["x"])
    assert kit.assets.email.status == "error"
    assert kit.assets.email.message == "provider timeout"
    assert kit.assets.landing.status == "ok"


async def test_regenerate_sends_the_asset_and_hint(
    client: PromoKitClient, promokit: FakePromoKit
) -> None:
    asset = await client.regenerate(
        AssetName.EMAIL, EVENT, tweak_hint="more playful", platforms=["x"]
    )
    assert isinstance(asset, EmailAsset)
    assert asset.subject is not None and "more playful" in asset.subject
    [(path, body)] = promokit.requests
    assert path == "/promokit/regenerate"
    assert body["asset"] == "email"
    assert body["options"]["tweakHint"] == "more playful"

    assert isinstance(await client.regenerate(AssetName.SOCIAL, EVENT), SocialAsset)
    assert isinstance(await client.regenerate(AssetName.POSTER, EVENT), PosterAsset)
    assert "tweakHint" not in promokit.requests[-1][1]["options"]


async def test_unreachable_promokit_raises_unavailable(
    client: PromoKitClient, promokit: FakePromoKit
) -> None:
    promokit.unreachable = True
    with pytest.raises(PromoKitUnavailable) as raised:
        await client.generate(EVENT, platforms=["x"])
    assert raised.value.status_code == 502


@pytest.mark.parametrize("status", [401, 429, 500, 503])
async def test_an_error_status_raises_unavailable(
    client: PromoKitClient, promokit: FakePromoKit, status: int
) -> None:
    promokit.status_code = status
    with pytest.raises(PromoKitUnavailable):
        await client.regenerate(AssetName.EMAIL, EVENT)


async def test_a_400_from_promokit_is_passed_on_as_a_400(
    client: PromoKitClient, promokit: FakePromoKit
) -> None:
    promokit.reject_with = {"error": "validation_error", "details": ["title too long"]}
    with pytest.raises(PromoKitRejected) as raised:
        await client.generate(EVENT, platforms=["x"])
    assert raised.value.status_code == 400
    assert raised.value.details == promokit.reject_with


async def test_a_response_of_the_wrong_shape_raises_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"assets": {"social": {"status": "maybe"}}})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = PromoKitClient(http, base_url=fake.BASE_URL, api_key=None, timeout_seconds=5)
    with pytest.raises(PromoKitUnavailable):
        await client.generate(EVENT, platforms=["x"])

    not_json = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text="<html>"))
    )
    client = PromoKitClient(not_json, base_url=fake.BASE_URL, api_key=None, timeout_seconds=5)
    with pytest.raises(PromoKitUnavailable):
        await client.generate(EVENT, platforms=["x"])


async def test_poster_is_decoded_from_a_data_url(client: PromoKitClient) -> None:
    png = fake.png_bytes(7)
    poster = await client.fetch_poster(fake.data_url(png))
    assert poster.data == png
    assert poster.content_type == "image/png"
    assert hashing.sha256_hex(poster.data) == hashing.sha256_hex(png)


async def test_poster_is_downloaded_from_an_http_url(
    client: PromoKitClient, promokit: FakePromoKit
) -> None:
    poster = await client.fetch_poster(f"{fake.BASE_URL}/posters/3.png")
    assert poster.data == promokit.poster_png(3)


@pytest.mark.parametrize(
    "url",
    [
        "data:image/png,not-base64",
        "data:image/png;base64,@@@@",
        "data:text/html;base64,PGI+",
        "data:image/png;base64,",
    ],
)
async def test_a_bad_poster_data_url_is_rejected(client: PromoKitClient, url: str) -> None:
    with pytest.raises(PosterDownloadError):
        await client.fetch_poster(url)


async def test_a_failed_poster_download_is_rejected(
    client: PromoKitClient, promokit: FakePromoKit
) -> None:
    promokit.poster_download_fails = True
    with pytest.raises(PosterDownloadError, match="500"):
        await client.fetch_poster(f"{fake.BASE_URL}/posters/3.png")
    promokit.unreachable = True
    with pytest.raises(PosterDownloadError):
        await client.fetch_poster(f"{fake.BASE_URL}/posters/3.png")


# --- The published contract (promo-kit architecture §5, and the input bounds of its §10) ------


async def test_the_largest_requests_promo_tor_accepts_are_inside_promokits_contract(
    client: PromoKitClient, promokit: FakePromoKit
) -> None:
    # The bounds of `schemas.events.EventIn`, `CampaignOptions` and the tweak hint.
    event = {
        "title": "t" * 300,
        "description": "d" * 5000,
        "imageUrl": "https://host.test/" + "i" * 494,
        "category": "c" * 512,
        "eventDate": "2026-12-01T19:30:00+01:00",
        "venue": "v" * 512,
        "price": "p" * 512,
    }
    examples = ["e" * 5000] * 10
    kit = await client.generate(event, platforms=["instagram", "x"], brand_voice_examples=examples)
    assert kit.assets.social.status == "ok"
    for asset in AssetName:
        result = await client.regenerate(
            asset,
            event,
            tweak_hint="h" * 500,
            platforms=["instagram", "x"],
            brand_voice_examples=examples,
        )
        assert result.status == "ok"
    # No social platform enabled: promo-kit takes an empty list, and the default when it is absent.
    assert (await client.generate(event, platforms=[])).assets.social.variants == []


@pytest.mark.parametrize(
    ("path", "body", "location"),
    [
        ("/promokit", {"event": {"title": "Jazz"}}, ["body", "event", "description"]),
        ("/promokit", {"event": {"description": "Live"}}, ["body", "event", "title"]),
        (
            "/promokit",
            {"event": {"title": "t" * 301, "description": "Live"}},
            ["body", "event", "title"],
        ),
        (
            "/promokit",
            {"event": {"title": "Jazz", "description": "Live", "venue": "v" * 513}},
            ["body", "event", "venue"],
        ),
        (
            "/promokit",
            {"event": {"title": "Jazz", "description": "Live"}, "options": {"platforms": ["fb"]}},
            ["body", "options", "platforms"],
        ),
        (
            "/promokit",
            {
                "event": {"title": "Jazz", "description": "Live"},
                "options": {"platforms": ["x", "x", "x"]},
            },
            ["body", "options", "platforms"],
        ),
        (
            "/promokit",
            {
                "event": {"title": "Jazz", "description": "Live"},
                "options": {"brandVoiceExamples": ["e"] * 11},
            },
            ["body", "options", "brandVoiceExamples"],
        ),
        (
            "/promokit/regenerate",
            {"asset": "banner", "event": {"title": "Jazz", "description": "Live"}},
            ["body", "asset"],
        ),
        (
            "/promokit/regenerate",
            {
                "asset": "email",
                "event": {"title": "Jazz", "description": "Live"},
                "options": {"tweakHint": "h" * 501},
            },
            ["body", "options", "tweakHint"],
        ),
    ],
)
async def test_the_fake_refuses_what_promokit_refuses(
    promokit: FakePromoKit, path: str, body: dict[str, object], location: list[str]
) -> None:
    http = httpx.AsyncClient(transport=httpx.MockTransport(promokit.handle))
    response = await http.post(
        fake.BASE_URL + path, json=body, headers={"Authorization": f"Bearer {fake.API_KEY}"}
    )
    assert response.status_code == 400
    assert response.json()["error"] == "validation_error"
    assert [detail["loc"] for detail in response.json()["details"]] == [location]


async def test_the_fake_refuses_a_missing_or_wrong_key_as_promokit_does(
    promokit: FakePromoKit,
) -> None:
    http = httpx.AsyncClient(transport=httpx.MockTransport(promokit.handle))
    body = {"event": {"title": "Jazz", "description": "Live"}}
    for headers in ({}, {"Authorization": "Bearer wrong"}):
        response = await http.post(fake.BASE_URL + "/promokit", json=body, headers=headers)
        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid or missing API key"}


async def test_the_ticket_address_is_sent_with_the_event(
    client: PromoKitClient, promokit: FakePromoKit
) -> None:
    # promo-kit ignores a field it does not know (architecture §9), and the fake does as it does.
    event = {**EVENT, "ticketUrl": "https://host.test/tickets/1"}
    await client.generate(event, platforms=["x"])
    await client.regenerate(AssetName.LANDING, event)
    assert [body["event"]["ticketUrl"] for _, body in promokit.requests] == [
        "https://host.test/tickets/1"
    ] * 2
