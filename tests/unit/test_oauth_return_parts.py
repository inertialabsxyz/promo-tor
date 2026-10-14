"""The parts of the OAuth return that need no network: the origin of an address, the permitted
origins setting and the callback's page (architecture §13, §15; FR-7)."""

import pytest
from pydantic import ValidationError

from promotor.config import Settings
from promotor.connections import result_page
from promotor.origins import origin
from promotor.schemas.enums import OAuthChannel, OAuthResult


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://tickets.example/admin", "https://tickets.example"),
        ("HTTPS://Tickets.EXAMPLE/admin?x=1", "https://tickets.example"),
        ("http://localhost:8080/connections", "http://localhost:8080"),
        ("https://tickets.example:443/", "https://tickets.example:443"),
        ("https://[::1]:8080/", "https://[::1]:8080"),
        ("https://tickets.example", "https://tickets.example"),
    ],
)
def test_the_origin_of_an_address(url: str, expected: str) -> None:
    assert origin(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "",
        "tickets.example/admin",
        "/admin",
        "//tickets.example/admin",
        "ftp://tickets.example/",
        "javascript:alert(1)",
        "https://user:pass@tickets.example/",
        "https://@tickets.example/",
        "https://tickets.example\\@evil.example/",
        "https://tickets.example/#x",
        "https://tickets.example/a b",
        "https://tickets.example/\tb",
        "https://tickets.example/\x00",
        "https://tickëts.example/",
        "https://tickets.example:99999/",
        "https:///admin",
        "https://tickets.example/" + "a" * 2048,
    ],
)
def test_an_address_that_cannot_be_a_return_address_has_no_origin(url: str) -> None:
    assert origin(url) is None


def test_the_permitted_origins_are_read_with_commas_and_normalised() -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]  # pydantic-settings' own argument
        oauth_return_origins="https://Tickets.Example, http://localhost:8080/",  # type: ignore[arg-type]  # read from the environment as text
    )
    assert settings.oauth_return_origins == ["https://tickets.example", "http://localhost:8080"]


def test_no_origin_is_permitted_by_default() -> None:
    assert Settings(_env_file=None).oauth_return_origins == []  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "value", ["https://tickets.example/admin", "tickets.example", "https://t.example?x=1"]
)
def test_a_permitted_origin_with_a_path_or_no_scheme_is_refused(value: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, oauth_return_origins=[value])  # type: ignore[call-arg]


@pytest.mark.parametrize("result", list(OAuthResult))
@pytest.mark.parametrize("channel", list(OAuthChannel))
def test_the_page_has_words_and_a_status_for_each_result(
    channel: OAuthChannel, result: OAuthResult
) -> None:
    page = result_page.render(channel, result)
    assert f'<code id="result">{result.value}</code>' in page
    assert ("X" if channel is OAuthChannel.X else "Instagram") in page
    assert result in result_page.STATUS
    assert (result_page.STATUS[result] == 200) is (result is OAuthResult.CONNECTED)


def test_the_page_escapes_the_account_type_that_instagram_gave() -> None:
    page = result_page.render(
        OAuthChannel.INSTAGRAM,
        OAuthResult.INSTAGRAM_ACCOUNT_NOT_PROFESSIONAL,
        "<script>alert(1)</script>",
    )
    assert "<script>" not in page
    assert "&lt;script&gt;" in page
