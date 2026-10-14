"""The words and the dates that a console page shows to a person.

The rules are those of the admin design guidelines of the efimera-ticket repository
(`planning/admin-design-guidelines.md`): a status has words and a colour, a label is never a
field name of the API, and a date is a date for people in the time zone of the venue. The exact
values (the status of the API, a time with its offset) stay on the page, in "Technical details".
"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

# The time zone of each date that a page shows, and the default of each time zone field.
DISPLAY_TIME_ZONE = "Europe/Madrid"
_ZONE = ZoneInfo(DISPLAY_TIME_ZONE)

# Not `strftime("%A")`: its words change with the locale of the process.
_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MONTHS = (
    "January", "February", "March", "April", "May", "June", "July", "August", "September",
    "October", "November", "December",
)  # fmt: skip

# The tones are the status colours of the token file. An empty tone is the neutral label.
OK, WARN, BAD, INFO, NEUTRAL = "ok", "warn", "bad", "info", ""

# The words and the tone of each status of the API, by the thing that has the status.
STATUS_WORDS: dict[str, dict[str, tuple[str, str]]] = {
    "item": {
        "draft": ("Needs your approval", WARN),
        "needs_reapproval": ("Needs a new approval", WARN),
        "approved": ("Approved", INFO),
        "scheduled": ("Approved and planned", INFO),
        "publishing": ("In progress", INFO),
        "published": ("Published", OK),
        "failed": ("Failed", BAD),
        "cancelled": ("Cancelled", BAD),
        "paused": ("Paused", NEUTRAL),
    },
    "asset": {
        "ok": ("Made", OK),
        "error": ("Not made", BAD),
    },
    "campaign": {
        "active": ("Campaign in progress", INFO),
        "cancelled": ("Campaign cancelled", BAD),
    },
    "event": {
        "active": ("On sale", OK),
        "sold_out": ("Sold out", WARN),
        "cancelled": ("Event cancelled", BAD),
    },
    "suggestion": {
        "open": ("Needs your decision", WARN),
        "accepted": ("Accepted", OK),
        "rejected": ("Rejected", NEUTRAL),
        "expired": ("Expired", NEUTRAL),
    },
    "connection": {
        "connected": ("Connected", OK),
        "expired": ("Expired", BAD),
        "revoked": ("Revoked", BAD),
        "not connected": ("Not connected", NEUTRAL),
    },
}

PLATFORM_WORDS = {"x": "X", "instagram": "Instagram"}
VARIANT_WORDS = {
    "announce": "announcement post",
    "mid": "reminder post",
    "lastcall": "last call post",
    "extra": "extra post",
}
KIND_WORDS = {"landing": "Web page", "email": "Email", "poster": "Poster"}
# What promo-kit makes again, in a sentence: "Make the social posts again".
ASSET_WORDS = {
    "social": "social posts",
    "email": "email",
    "landing": "web page",
    "poster": "poster",
}
CHANNEL_WORDS = {"email": "Email", "x": "X", "instagram": "Instagram"}

# The language of the fixed text of a landing page (architecture §12).
LANGUAGE_WORDS = {"en": "English", "es": "Spanish"}
# What a failure code of the api means, for a person. The code stays on the page.
FAILURE_WORDS = {
    "missed_slot": "The planned time passed before the item was sent.",
    "connection_expired": "The connection of the channel is expired. Connect the channel again.",
    "connection_missing": "The channel is not connected. Connect the channel.",
    "constraint_violation": "The channel does not accept this content.",
    "channel_error": "The channel gave an error.",
    "approval_invalid": "The approval was not valid at the planned time.",
}
# The result of a connection to X or Instagram, after the consent (architecture §13, §20.3): what
# occurred, and what to do. `{channel}` is the name of the platform. The code stays on the page.
_AGAIN = "Connect {channel} again."
CONNECTION_RESULT_WORDS = {
    "oauth_consent_denied": ("Access was not given on {channel}.", (_AGAIN,)),
    "oauth_state_invalid": (
        "The connection took more than 10 minutes, or it was used already.",
        (_AGAIN,),
    ),
    "oauth_exchange_failed": (
        "{channel} did not accept the connection.",
        (_AGAIN, "If this occurs again, tell the operator."),
    ),
    "instagram_account_not_professional": (
        "This Instagram account is a personal account. promo-tor can publish only to a Business "
        "or Creator account.",
        (
            "In the Instagram app, go to Settings → Account type and tools → Switch to "
            "professional account.",
            "Then connect Instagram again.",
        ),
    ),
    "oauth_provider_unavailable": (
        "{channel} did not answer.",
        ("Wait some minutes, then connect {channel} again.",),
    ),
    "oauth_not_configured": ("promo-tor is not set up for {channel}.", ("Tell the operator.",)),
}
_RESULT_CODE = re.compile(r"[a-z_]{1,64}")
SUGGESTION_WORDS = {
    "new_post": "New post",
    "reschedule": "Change the time of a post",
    "rewrite": "Change the text of a post",
    "pause": "Pause a post",
}


def _plain(value: Any) -> str:
    """A value of the API as text: an enum gives its value."""
    return str(getattr(value, "value", value))


def _readable(value: str) -> str:
    """A value that has no words of its own: `sold_out` gives `Sold out`."""
    return value.replace("_", " ").capitalize()


def status_words(kind: str, value: Any) -> tuple[str, str]:
    """The words and the tone of a status. A status that this module does not know is shown
    with its own value and the neutral tone: the page never hides a status."""
    plain = _plain(value)
    return STATUS_WORDS.get(kind, {}).get(plain, (_readable(plain), NEUTRAL))


def item_title(item: Any) -> str:
    """The title of an item in plain words: `Instagram: reminder post`, `Email`, `Web page`."""
    kind = _plain(item.kind)
    if kind != "social":
        return KIND_WORDS.get(kind, _readable(kind))
    platform = _plain(item.platform) if item.platform else ""
    variant = _plain(item.variant) if item.variant else ""
    words = VARIANT_WORDS.get(variant, f"{variant} post".strip())
    return f"{PLATFORM_WORDS.get(platform, _readable(platform))}: {words}"


def item_kind_line(item: Any) -> str:
    """The values of the API that give an item its title: `social · x · announce`."""
    parts = [item.kind, getattr(item, "platform", None), getattr(item, "variant", None)]
    return " · ".join(_plain(part) for part in parts if part)


def asset_words(asset: Any) -> str:
    plain = _plain(asset)
    return ASSET_WORDS.get(plain, plain)


def asset_progress(asset: Any) -> str:
    """The text that a form shows while promo-kit makes an asset again (`progress.js`)."""
    words = asset_words(asset)
    verb = "are" if words.endswith("s") else "is"
    return (
        f"The request is in progress. The {words} {verb} being made again. "
        "This can take up to two minutes. Do not close this page."
    )


def failure_words(code: Any) -> str:
    plain = _plain(code)
    return FAILURE_WORDS.get(plain, "The item was not published.")


def channel_words(channel: Any) -> str:
    plain = _plain(channel)
    return CHANNEL_WORDS.get(plain, _readable(plain))


@dataclass(frozen=True)
class ConnectionResult:
    """The result of a connection, in words for people."""

    channel: str
    code: str
    connected: bool
    headline: str
    lines: tuple[str, ...]


def connection_result(channel: str | None, code: str | None) -> ConnectionResult | None:
    """The result that the api put in the address of the connections page, after the consent of
    X or Instagram. `None` if the address has no result for one of these channels. A code that
    the console does not know is shown with the code."""
    if channel not in PLATFORM_WORDS or not code:
        return None
    name = PLATFORM_WORDS[channel]
    shown = code if _RESULT_CODE.fullmatch(code) else "unknown"
    if shown == "connected":
        return ConnectionResult(channel, shown, True, f"{name} is connected.", ())
    what, steps = CONNECTION_RESULT_WORDS.get(
        shown, ("The connection did not complete.", (_AGAIN,))
    )
    return ConnectionResult(
        channel,
        shown,
        False,
        f"{name} is not connected. " + what.format(channel=name),
        tuple(step.format(channel=name) for step in steps),
    )


def suggestion_words(kind: Any) -> str:
    plain = _plain(kind)
    return SUGGESTION_WORDS.get(plain, _readable(plain))


def language_words(locale: Any) -> str:
    """The `locale` of landing content as a word: `es` gives `Spanish (es)`."""
    plain = _plain(locale)
    return f"{LANGUAGE_WORDS[plain]} ({plain})" if plain in LANGUAGE_WORDS else plain


def field_words(name: str) -> str:
    """A setting of a connection as a label: `from_address` gives `From address`."""
    return _readable(name)


def _moment(value: datetime | str | None) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def people_date(value: datetime | str | None) -> str:
    """A date for people, in the time zone of the venue: `Friday 16 October 2026, 20:30`.

    A text that is not a date is shown as it is. A time with no zone is not moved."""
    moment = _moment(value)
    if moment is None:
        return value if isinstance(value, str) else ""
    local = moment.astimezone(_ZONE) if moment.tzinfo is not None else moment
    day, month = _DAYS[local.weekday()], _MONTHS[local.month - 1]
    return f"{day} {local.day} {month} {local.year}, {local:%H:%M}"


def machine_date(value: datetime | str | None) -> str:
    """The value of the `datetime` attribute of a `time` element."""
    moment = _moment(value)
    return moment.isoformat() if moment is not None else ""
