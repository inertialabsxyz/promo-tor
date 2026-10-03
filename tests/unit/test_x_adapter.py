"""The X adapter's pure parts: the weighted length, `validate`, and matching a post X lists to
the approved text (architecture §11). No network and no database."""

from typing import Any, cast

import pytest
from tests.fakes.x import fixture

from promotor.channels.x import MAX_WEIGHTED_LENGTH, XAdapter, is_same_text, weighted_length
from promotor.connections.oauth import pkce_challenge

LONG_URL = "https://centre.example/events/midsummer-jazz-night-1a2b3c4d/index.html?utm_source=x"


@pytest.fixture
def adapter() -> XAdapter:
    # `validate` uses nothing of the runtime.
    return XAdapter(cast(Any, None))


# --- The weighted length ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "length"),
    [
        ("", 0),
        ("hello", 5),
        ("a" * 280, 280),
        # General punctuation (a dash, curly quotes) weighs 1; the euro sign weighs 2.
        ("Doors 19:30 — “jazz” & blues!", 29),
        ("€12", 4),
        # Composed and decomposed forms count the same: the count is made after NFC.
        ("café", 4),
        ("café", 4),
        # Text outside the light ranges weighs 2 a character.
        ("日本語", 6),
        ("한국어", 6),
        # An emoji weighs 2, however many code points it is written with.
        ("👾", 2),
        ("❤️", 2),
        ("🙋🏽", 2),
        ("👨‍🎤", 2),
        ("👨‍👩‍👧‍👦", 2),
        ("🇮🇪", 2),
        ("1️⃣", 2),
        ("🏴󠁧󠁢󠁳󠁣󠁴󠁿", 2),
        ("🎷🎺", 4),
        ("Jazz 🎷 night ❤️", 16),
        # Every URL weighs 23, whatever its length.
        ("https://x.com", 23),
        (LONG_URL, 23),
        (f"Tickets: {LONG_URL}", 32),
        (f"{LONG_URL} and {LONG_URL}", 51),
        ("http://centre.example/a?b=c&d=e#f", 23),
        # Punctuation after a URL is not part of it.
        (f"Book now ({LONG_URL}).", 35),
        (f"{LONG_URL}!", 24),
    ],
)
def test_weighted_length_follows_xs_rules(text: str, length: int) -> None:
    assert weighted_length(text) == length


@pytest.mark.parametrize(
    ("text", "length"),
    [
        # X turns a bare domain into a 23-character link only if its ending is a real one. The
        # adapter has no list of endings, so a bare domain counts as a link if that is more.
        ("centre.example", 23),
        ("see centre.example/jazz now", 31),
        ("a-very-long-subdomain-name.of-the.centre.example", 48),
        # Not domains: an email address, a time, an abbreviation.
        ("news@centre.example", 19),
        ("19.30", 5),
        ("e.g. this", 9),
    ],
)
def test_where_xs_tables_are_needed_the_count_is_the_higher_reading(text: str, length: int) -> None:
    assert weighted_length(text) == length


# --- validate -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "a" * 280,
        "日" * 140,
        "🎷" * 140,
        "a" * 257 + LONG_URL,
        "Jazz & blues\n\nFriday 19:30 ❤️ " + LONG_URL,
    ],
)
async def test_text_within_the_limit_has_no_violation(adapter: XAdapter, text: str) -> None:
    assert await adapter.validate({"text": text}) == []


@pytest.mark.parametrize(
    ("text", "length"),
    [
        ("a" * 281, 281),
        ("日" * 141, 282),
        ("🎷" * 141, 282),
        ("a" * 258 + LONG_URL, 281),
        ("a" * 270 + "❤️" * 6, 282),
    ],
)
async def test_text_over_the_limit_is_a_violation(
    adapter: XAdapter, text: str, length: int
) -> None:
    [violation] = await adapter.validate({"text": text})
    assert (violation.code, violation.field) == ("text_too_long", "text")
    assert violation.message == (
        f"the post is {length} weighted characters; X allows {MAX_WEIGHTED_LENGTH}"
    )


@pytest.mark.parametrize("content", [{}, {"text": ""}, {"text": "  \n "}, {"text": 5}])
async def test_a_post_without_text_is_a_violation(
    adapter: XAdapter, content: dict[str, Any]
) -> None:
    [violation] = await adapter.validate(content)
    assert (violation.code, violation.field) == ("text_missing", "text")


# --- Matching a listed post to the approved text ------------------------------------------------


def _post(text: str, urls: list[dict[str, str]] | None = None) -> dict[str, Any]:
    post: dict[str, Any] = {"id": "1346889436626259968", "text": text}
    if urls is not None:
        post["entities"] = {"urls": urls}
    return post


def test_the_recorded_post_matches_the_text_that_made_it() -> None:
    [post] = fixture("user_posts")["data"]
    approved = "Jazz & blues this Friday. Tickets: https://centre.example/events/jazz-night"
    assert is_same_text(approved, post)
    assert not is_same_text(approved + "!", post)
    assert not is_same_text("Jazz &amp; blues this Friday. Tickets: https://t.co/AbCdEf1234", post)


@pytest.mark.parametrize(
    ("approved", "post"),
    [
        ("Jazz night", _post("Jazz night")),
        # X trims the ends of a post.
        ("  Jazz night \n", _post("Jazz night")),
        # X returns `&`, `<` and `>` as entities — one level deep.
        ("R&B <3 > pop", _post("R&amp;B &lt;3 &gt; pop")),
        ("write &amp; for &", _post("write &amp;amp; for &amp;")),
        # Decomposed text is the same post as its composed form.
        ("café night", _post("café night")),
        # A link X expanded to exactly what was written.
        (
            "Book: https://centre.example/jazz",
            _post(
                "Book: https://t.co/abc123",
                [{"url": "https://t.co/abc123", "expanded_url": "https://centre.example/jazz"}],
            ),
        ),
        # A link X expanded differently from what was written (a bare domain gains a scheme):
        # the texts around the links are compared.
        (
            "Book at centre.example/jazz today",
            _post(
                "Book at https://t.co/abc123 today",
                [{"url": "https://t.co/abc123", "expanded_url": "http://centre.example/jazz"}],
            ),
        ),
        # No entities were returned.
        ("Book: https://centre.example/jazz ❤️", _post("Book: https://t.co/abc123 ❤️")),
    ],
)
def test_a_post_x_lists_is_recognised_as_the_approved_text(
    approved: str, post: dict[str, Any]
) -> None:
    assert is_same_text(approved, post)


@pytest.mark.parametrize(
    ("approved", "post"),
    [
        ("Jazz night", _post("Jazz night!")),
        ("Jazz night", _post("jazz night")),
        ("Jazz night", {"id": "1"}),
        ("Jazz night", _post("Jazz night https://t.co/abc123")),
        ("Book: https://centre.example/jazz", _post("Book now: https://t.co/abc123")),
        ("R&amp;B", _post("R&amp;B")),
    ],
)
def test_a_different_post_is_not_mistaken_for_the_approved_text(
    approved: str, post: dict[str, Any]
) -> None:
    assert not is_same_text(approved, post)


# --- PKCE ---------------------------------------------------------------------------------------


def test_the_pkce_challenge_is_s256() -> None:
    # RFC 7636, appendix B.
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert pkce_challenge(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
