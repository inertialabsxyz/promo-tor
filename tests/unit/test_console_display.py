"""The words and the dates for people (`console/display.py`; the admin design guidelines)."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from promotor.console import display
from promotor.schemas.enums import (
    AssetName,
    AssetStatus,
    CampaignStatus,
    ConnectionChannel,
    ConnectionStatus,
    EventStatus,
    FailureCode,
    ItemStatus,
    OAuthChannel,
    OAuthResult,
    Platform,
    ProposalKind,
    ProposalStatus,
    Variant,
)

TONES = {display.OK, display.WARN, display.BAD, display.INFO, display.NEUTRAL}


@pytest.mark.parametrize(
    ("kind", "statuses"),
    [
        ("item", ItemStatus),
        ("asset", AssetStatus),
        ("campaign", CampaignStatus),
        ("event", EventStatus),
        ("suggestion", ProposalStatus),
        ("connection", ConnectionStatus),
    ],
)
def test_each_status_of_the_api_has_words_and_a_tone(kind: str, statuses: type) -> None:
    for status in statuses:  # type: ignore[attr-defined]  # an enum class
        words, tone = display.status_words(kind, status)
        assert (words, tone) == display.STATUS_WORDS[kind][status.value]
        # Sentence case, and never the field value of the api.
        assert words[0].isupper() and "_" not in words and tone in TONES
    assert set(display.STATUS_WORDS[kind]) - {"not connected"} == {s.value for s in statuses}  # type: ignore[attr-defined]


def test_the_words_of_the_mockup() -> None:
    assert display.status_words("item", "draft") == ("Needs your approval", "warn")
    assert display.status_words("item", ItemStatus.SCHEDULED) == ("Approved and planned", "info")
    assert display.status_words("item", "published") == ("Published", "ok")
    assert display.status_words("campaign", "active") == ("Campaign in progress", "info")
    # The same value has different words for a different thing.
    assert (
        display.status_words("event", "active")[0] != display.status_words("campaign", "active")[0]
    )


def test_a_status_that_is_not_known_is_shown_and_not_hidden() -> None:
    assert display.status_words("item", "a_new_status") == ("A new status", "")
    assert display.status_words("no_such_kind", "open") == ("Open", "")


def test_each_item_has_a_title_in_plain_words() -> None:
    def title(kind: str, platform: Platform | None = None, variant: Variant | None = None) -> str:
        return display.item_title(SimpleNamespace(kind=kind, platform=platform, variant=variant))

    assert title("landing") == "Web page"
    assert title("email") == "Email"
    assert title("poster") == "Poster"
    assert title("social", Platform.INSTAGRAM, Variant.MID) == "Instagram: reminder post"
    assert title("social", Platform.INSTAGRAM, Variant.LASTCALL) == "Instagram: last call post"
    assert title("social", Platform.X, Variant.ANNOUNCE) == "X: announcement post"
    assert title("social", Platform.X, Variant.EXTRA) == "X: extra post"
    # Each platform and each variant of the api has words.
    assert set(display.PLATFORM_WORDS) == {platform.value for platform in Platform}
    assert set(display.VARIANT_WORDS) == {variant.value for variant in Variant}
    item = SimpleNamespace(kind="social", platform=Platform.X, variant=Variant.ANNOUNCE)
    assert display.item_kind_line(item) == "social · x · announce"
    assert display.item_kind_line(SimpleNamespace(kind="email")) == "email"


def test_the_other_values_of_the_api_have_words() -> None:
    assert set(display.ASSET_WORDS) == {asset.value for asset in AssetName}
    assert set(display.CHANNEL_WORDS) == {channel.value for channel in ConnectionChannel}
    assert set(display.SUGGESTION_WORDS) == {kind.value for kind in ProposalKind}
    assert set(display.FAILURE_WORDS) == {code.value for code in FailureCode}
    assert display.suggestion_words(ProposalKind.RESCHEDULE) == "Change the time of a post"
    assert display.field_words("from_address") == "From address"
    for asset in AssetName:
        text = display.asset_progress(asset)
        assert text.startswith("The request is in progress. The ")
        assert "up to two minutes" in text and "promo-kit" not in text
    assert "The social posts are being made again." in display.asset_progress(AssetName.SOCIAL)
    assert "The email is being made again." in display.asset_progress(AssetName.EMAIL)


def test_a_date_is_a_date_for_people_in_the_time_zone_of_the_venue() -> None:
    assert display.DISPLAY_TIME_ZONE == "Europe/Madrid"
    # Winter: UTC+1. Summer: UTC+2.
    assert display.people_date(datetime(2026, 10, 16, 18, 30, tzinfo=UTC)) == (
        "Friday 16 October 2026, 20:30"
    )
    assert display.people_date(datetime(2026, 12, 1, 18, 30, tzinfo=UTC)) == (
        "Tuesday 1 December 2026, 19:30"
    )
    # A text of the api with an offset gives the same words.
    assert display.people_date("2026-12-01T19:30:00+01:00") == "Tuesday 1 December 2026, 19:30"
    assert display.people_date("2026-12-31T23:30:00+00:00") == "Friday 1 January 2027, 00:30"
    # Never an ISO timestamp.
    assert "T" not in display.people_date("2026-12-01T19:30:00+01:00").split(" ", 1)[1]
    assert display.people_date(None) == "" and display.people_date("") == ""
    # A text that is not a date is shown as it is.
    assert display.people_date("next week") == "next week"
    assert display.machine_date("2026-12-01T19:30:00+01:00") == "2026-12-01T19:30:00+01:00"
    assert display.machine_date("next week") == ""


# --- The result of a connection (architecture §13, §20.3) ---------------------------------------


@pytest.mark.parametrize("result", list(OAuthResult))
@pytest.mark.parametrize("channel", list(OAuthChannel))
def test_each_result_of_the_api_has_its_own_words(
    channel: OAuthChannel, result: OAuthResult
) -> None:
    shown = display.connection_result(channel.value, result.value)
    assert shown is not None
    assert shown.code == result.value
    assert shown.connected is (result is OAuthResult.CONNECTED)
    assert "did not complete" not in shown.headline
    if not shown.connected:
        assert shown.lines, "a refusal says what to do"


def test_a_personal_instagram_account_gets_the_steps_in_the_app() -> None:
    shown = display.connection_result("instagram", "instagram_account_not_professional")
    assert shown is not None
    assert "Business or Creator account" in shown.headline
    assert any("Switch to professional account" in line for line in shown.lines)


@pytest.mark.parametrize(
    ("channel", "code"), [(None, "connected"), ("email", "connected"), ("x", None), ("x", "")]
)
def test_no_result_without_an_oauth_channel_and_a_code(
    channel: str | None, code: str | None
) -> None:
    assert display.connection_result(channel, code) is None


def test_a_code_that_is_not_a_code_is_shown_as_unknown() -> None:
    shown = display.connection_result("x", "<script>")
    assert shown is not None and shown.code == "unknown" and not shown.connected
