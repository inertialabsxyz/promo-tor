"""The Instagram adapter's pure parts: the caption and poster limits (architecture §11)."""

import io

import pytest
from PIL import Image
from tests.stub_checks import bare_runtime

from promotor.channels import instagram
from promotor.channels.instagram import (
    InstagramAdapter,
    caption_length,
    caption_violations,
    poster_violations,
)
from promotor.connections import oauth


def _png(width: int, height: int, mode: str = "RGBA") -> bytes:
    out = io.BytesIO()
    Image.new(mode, (width, height)).save(out, format="PNG")
    return out.getvalue()


def _codes(violations: list[instagram.ConstraintViolation]) -> list[str]:
    return [violation.code for violation in violations]


@pytest.mark.parametrize(
    ("text", "length"),
    [("", 0), ("jazz", 4), ("café", 4), ("日本", 2), ("🎷", 2), ("a\nb", 3), ("👨‍👩‍👧", 8)],
)
def test_caption_length_counts_an_astral_character_as_two(text: str, length: int) -> None:
    assert caption_length(text) == length


@pytest.mark.parametrize("text", [None, "", "   ", "\n\t", 7])
def test_a_missing_caption_is_a_violation(text: object) -> None:
    assert _codes(caption_violations(text)) == ["text_missing"]


def test_the_caption_limits() -> None:
    assert caption_violations("a" * 2200) == []
    assert _codes(caption_violations("a" * 2201)) == ["text_too_long"]
    assert caption_violations(" ".join(["#jazz"] * 30)) == []
    assert _codes(caption_violations(" ".join(["#jazz"] * 31))) == ["too_many_hashtags"]
    assert caption_violations(" ".join(["@thecentre"] * 20)) == []
    assert _codes(caption_violations(" ".join(["@thecentre"] * 21))) == ["too_many_mentions"]
    # Every limit that is broken is reported.
    everything = " ".join(["#jazz"] * 31 + ["@thecentre"] * 21) + "a" * 2200
    assert _codes(caption_violations(everything)) == [
        "text_too_long",
        "too_many_hashtags",
        "too_many_mentions",
    ]
    assert all(violation.field == "text" for violation in caption_violations(everything))


def test_what_counts_as_a_hashtag_or_a_mention() -> None:
    # A bare `#` or `@`, and an email address, are neither.
    plain = "# 1 in the charts @ 8pm — write to box@centre.example " * 25
    assert caption_violations(plain) == []
    # Tags written without spaces are still tags.
    assert _codes(caption_violations("#a" * 31)) == ["too_many_hashtags"]


@pytest.mark.parametrize(
    ("width", "height", "allowed"),
    [
        (4, 5, True),
        (800, 1000, True),
        (1080, 1350, True),
        (1, 1, True),
        (191, 100, True),
        (799, 1000, False),
        (192, 100, False),
        (1000, 2000, False),
        (2000, 1000, False),
    ],
)
def test_the_aspect_ratio_range_is_four_to_five_up_to_1_91_to_one(
    width: int, height: int, allowed: bool
) -> None:
    violations = poster_violations(_png(width, height))
    assert _codes(violations) == ([] if allowed else ["poster_aspect_ratio"])


@pytest.mark.parametrize("data", [b"", b"not an image", b"\x89PNG\r\n\x1a\n truncated"])
def test_a_poster_that_cannot_become_a_jpeg_is_a_violation(data: bytes) -> None:
    [violation] = poster_violations(data)
    assert (violation.code, violation.field) == ("poster_unreadable", "poster_sha256")


def test_a_poster_too_large_as_a_jpeg_is_a_violation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(instagram, "MAX_IMAGE_BYTES", 100)
    assert _codes(poster_violations(_png(400, 400))) == ["poster_too_large"]


async def test_validate_reports_a_missing_poster_without_reading_the_store() -> None:
    adapter = InstagramAdapter(bare_runtime())
    violations = await adapter.validate({"text": "Jazz night", "poster_sha256": None})
    assert _codes(violations) == ["poster_missing"]
    violations = await adapter.validate({"poster_sha256": None})
    assert _codes(violations) == ["text_missing", "poster_missing"]


def test_the_scopes_are_least_privilege() -> None:
    # Read the account, publish, read aggregate insights. Not messages, not comments (NFR-3).
    assert oauth.INSTAGRAM_SCOPES == (
        "instagram_business_basic",
        "instagram_business_content_publish",
        "instagram_business_manage_insights",
    )
    assert instagram.BASE_URL == "https://graph.instagram.com/v25.0"
