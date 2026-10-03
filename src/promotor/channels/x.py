"""The X channel: `POST /2/tweets` with OAuth 2.0 user context.

Architecture §11. Owner: Phase A.5.

X's API, as documented at docs.x.com/x-api on 2026-10-03:

- `POST /2/tweets` with `{"text": ...}` creates a post and answers `201` with
  `{"data": {"id": ..., "text": ...}}`. It needs `tweet.read`, `tweet.write` and `users.read`.
- `GET /2/users/{id}/tweets` lists the account's own posts, newest first (`start_time`,
  `max_results` 5 to 100, `exclude`, `tweet.fields`).
- `GET /2/tweets/{id}?tweet.fields=public_metrics` gives a post's aggregate public metrics.
- A post is at most 280 *weighted* characters (twitter-text configuration v3): most Latin text
  weighs 1 a character, most other text 2, an emoji 2, and every URL 23.
- Errors are problem documents (`title`, `detail`, `type`, `status`). `401` means the token is
  not accepted; `429` is a rate limit, or a usage cap when its `type` says so.

X has no idempotency key. Exactly-once rests on asking first (EV-6): the time of the first
attempt is saved in the checkpoint before anything is sent, and every later attempt looks for
the approved text among the posts the account made since then. X also refuses a post whose text
duplicates a recent one; that refusal is taken as "already published", and the post is looked up.

The adapter sends the approved text and nothing else: X posts are text only (architecture §19).
"""

import re
import unicodedata
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import structlog

from promotor import __version__
from promotor.channels.base import (
    Checkpoint,
    ConstraintViolation,
    ItemContent,
    MetricSample,
    PermanentError,
    PublishedRef,
    PublishRequest,
    PublishResult,
    TransientError,
)
from promotor.connections import oauth
from promotor.connections import service as connections
from promotor.db.session import session_scope
from promotor.runtime import Runtime
from promotor.schemas.enums import ChannelName, ConnectionChannel, FailureCode, OAuthChannel

log = structlog.get_logger(__name__)

BASE_URL = "https://api.x.com"
USER_AGENT = f"promo-tor/{__version__}"
REQUEST_TIMEOUT_SECONDS = 30.0

# --- The weighted length (twitter-text configuration v3) ---------------------------------------

MAX_WEIGHTED_LENGTH = 280
_SCALE = 100
_DEFAULT_WEIGHT = 200
_LIGHT_WEIGHT = 100
# Code point ranges that weigh 1: Latin and its neighbours, and general punctuation.
_LIGHT_RANGES = ((0, 4351), (8192, 8205), (8208, 8223), (8242, 8247))
_URL_WEIGHT = 23 * _SCALE
_EMOJI_WEIGHT = 200

_URL_TAIL = r"(?:[/?#](?:[a-z0-9!*';:=+,.$/%#\[\]\-_~&|@?]*[a-z0-9=_#/+\-])?)?"
_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
# An emoji that can start a sequence, and the things that extend it.
_EMOJI = "[©®‼⁉™ℹ↔-↪⌚-⏿Ⓜ▪-◾☀-➿⤴⤵⬅-⭕〰〽㊗㊙\U0001f000-\U0001faff]"
_MODIFIER = "[\U0001f3fb-\U0001f3ff]"
_ELEMENT = f"{_EMOJI}(?:️|{_MODIFIER})?"
_SPECIAL = re.compile(
    # A URL with its scheme: 23, whatever its length.
    rf"(?P<url>https?://{_LABEL}(?:\.{_LABEL})*(?::\d+)?{_URL_TAIL})"
    # Emoji written as several code points — a flag, a keycap, a subdivision flag, a joined
    # sequence, a skin tone or a variation selector — weigh 2 as a whole.
    "|(?P<emoji>[\U0001f1e6-\U0001f1ff]{2}"
    "|[0-9#*]️?⃣"
    "|\U0001f3f4[\U000e0020-\U000e007e]+\U000e007f"
    f"|{_ELEMENT}(?:‍{_ELEMENT})+"
    f"|{_EMOJI}(?:️|{_MODIFIER}))"
    # A bare domain, which X may turn into a link: counted as the longer of the two readings.
    rf"|(?P<domain>(?<![@\w.-]){_LABEL}(?:\.{_LABEL})*\.[a-z]{{2,}}(?![\w@-]){_URL_TAIL})",
    re.IGNORECASE,
)


def _plain_weight(text: str) -> int:
    return sum(
        _LIGHT_WEIGHT
        if any(start <= ord(char) <= end for start, end in _LIGHT_RANGES)
        else _DEFAULT_WEIGHT
        for char in text
    )


def weighted_length(text: str) -> int:
    """The length X counts against its limit of 280.

    This follows X's published rules without X's tables of valid emoji and domain endings.
    Where the two could differ, the reading that counts more is used, so text that passes here
    is within X's limit in every ordinary case. X stays the judge: a post it still refuses
    fails with `channel_error`.
    """
    text = unicodedata.normalize("NFC", text)
    total, position = 0, 0
    for match in _SPECIAL.finditer(text):
        total += _plain_weight(text[position : match.start()])
        if match.lastgroup == "url":
            total += _URL_WEIGHT
        elif match.lastgroup == "emoji":
            total += _EMOJI_WEIGHT
        else:
            total += max(_URL_WEIGHT, _plain_weight(match.group()))
        position = match.end()
    total += _plain_weight(text[position:])
    return total // _SCALE


# --- Finding a post again ----------------------------------------------------------------------

# The first attempt's time (ISO 8601), saved before anything is sent.
ATTEMPTED_AT = "attempted_at"
# X's clock and ours may differ by this much.
_CLOCK_SKEW = timedelta(minutes=5)
_SEARCH_PAGE_SIZE = 100
_SHORT_LINK = re.compile(r"https://t\.co/\w+")
_LINK_MARK = "\x00"


def _canonical(text: str) -> str:
    return unicodedata.normalize("NFC", text).strip()


def _unescape(text: str) -> str:
    """X returns `<`, `>` and `&` in a post's text as HTML entities, one level deep."""
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def is_same_text(approved: str, post: dict[str, Any]) -> bool:
    """Whether a post X lists is the approved text. X stores each URL as a `t.co` link, so the
    post is compared with its links expanded, and then with the links of both left out."""
    posted = post.get("text")
    if not isinstance(posted, str):
        return False
    expanded = posted
    entities = post.get("entities")
    for link in entities.get("urls", []) if isinstance(entities, dict) else []:
        if isinstance(link, dict) and isinstance(link.get("url"), str):
            original = link.get("unwound_url") or link.get("expanded_url")
            if isinstance(original, str):
                expanded = expanded.replace(link["url"], original)
    approved = _canonical(approved)
    if _canonical(_unescape(expanded)) == approved:
        return True
    if not _SHORT_LINK.search(posted):
        return False
    masked_post = _SHORT_LINK.sub(_LINK_MARK, _canonical(_unescape(posted)))
    masked_approved = _SPECIAL.sub(
        lambda match: match.group() if match.lastgroup == "emoji" else _LINK_MARK, approved
    )
    return masked_post == masked_approved


# --- Metrics -----------------------------------------------------------------------------------

SOURCE = "x"
# X's aggregate counts for a post. Nothing here is about one reader.
METRICS = (
    "impression_count",
    "like_count",
    "reply_count",
    "retweet_count",
    "repost_count",
    "quote_count",
    "bookmark_count",
)

_USAGE_CAPPED = "usage-capped"
_DUPLICATE = "duplicate content"


class XAdapter:
    channel = ChannelName.X

    def __init__(self, rt: Runtime) -> None:
        self.rt = rt

    async def validate(self, content: ItemContent) -> list[ConstraintViolation]:
        text = content.get("text")
        if not isinstance(text, str) or not text.strip():
            return [ConstraintViolation("text_missing", "the post has no text", "text")]
        length = weighted_length(text)
        if length > MAX_WEIGHTED_LENGTH:
            return [
                ConstraintViolation(
                    "text_too_long",
                    f"the post is {length} weighted characters; X allows {MAX_WEIGHTED_LENGTH}",
                    "text",
                )
            ]
        return []

    async def publish(self, request: PublishRequest, checkpoint: Checkpoint) -> PublishResult:
        text = request.content["text"]
        token, user_id, username = await self._connection(request.organisation_id)
        if not checkpoint.data.get(ATTEMPTED_AT):
            # Saved before the send: from here on a retry looks for the post before it posts.
            await checkpoint.save(**{ATTEMPTED_AT: self.rt.clock.now().isoformat()})
        response = await self._request(token, "POST", "/2/tweets", json={"text": text})
        if _is_duplicate(response):
            # X already has this text on the account: nothing more is posted.
            found = await self._find(request, token, user_id, username, since=None)
            if found is None:
                raise TransientError(
                    "x refused the post as a duplicate but does not list the earlier one yet"
                )
            return found
        body = await self._parse(request.organisation_id, response)
        data = body.get("data")
        post_id = data.get("id") if isinstance(data, dict) else None
        if not isinstance(post_id, str) or not post_id.isdigit():
            # X made the post without naming it: the next attempt finds it before it posts.
            raise TransientError("x created a post without returning its ID")
        log.info("x_post_created", item_id=str(request.item_id), post_id=post_id)
        return PublishResult(ref=post_id, url=_permalink(username, post_id))

    async def reconcile(
        self, request: PublishRequest, checkpoint: Checkpoint
    ) -> PublishResult | None:
        attempted_at = checkpoint.data.get(ATTEMPTED_AT)
        if not attempted_at:
            # Nothing was sent: the time is recorded before the first send.
            return None
        token, user_id, username = await self._connection(request.organisation_id)
        since = datetime.fromisoformat(attempted_at) - _CLOCK_SKEW
        return await self._find(request, token, user_id, username, since=since)

    async def fetch_metrics(self, published: PublishedRef) -> MetricSample | None:
        if not published.ref.isdigit():
            return None
        token, _, _ = await self._connection(published.organisation_id)
        response = await self._request(
            token, "GET", f"/2/tweets/{published.ref}", params={"tweet.fields": "public_metrics"}
        )
        if response.status_code == 404:
            return None
        body = await self._parse(published.organisation_id, response)
        data = body.get("data")
        counts = data.get("public_metrics") if isinstance(data, dict) else None
        if not isinstance(counts, dict):
            # The post was deleted at X: a `200` with `errors` and no `data`.
            return None
        metrics = {
            name: counts[name]
            for name in METRICS
            if isinstance(counts.get(name), int) and not isinstance(counts[name], bool)
        }
        if not metrics:
            return None
        return MetricSample(source=SOURCE, metrics=metrics, collected_at=self.rt.clock.now())

    # --- X ----------------------------------------------------------------------------------

    async def _connection(self, organisation_id: uuid.UUID) -> tuple[str, str, str | None]:
        """The organisation's access token, and the account's user ID and username."""
        connection, credentials = await oauth.fresh_credentials(
            self.rt, organisation_id, OAuthChannel.X
        )
        token, user_id = credentials.get("access_token"), connection.settings.get("user_id")
        if not token or not isinstance(user_id, str) or not user_id.isdigit():
            raise PermanentError(FailureCode.CONNECTION_MISSING, "the X connection is incomplete")
        return token, user_id, connection.settings.get("username")

    async def _find(
        self,
        request: PublishRequest,
        token: str,
        user_id: str,
        username: str | None,
        *,
        since: datetime | None,
    ) -> PublishResult | None:
        """The account's post with the approved text, among those made since `since` (or its
        latest ones)."""
        params = {
            "max_results": str(_SEARCH_PAGE_SIZE),
            "exclude": "retweets,replies",
            "tweet.fields": "created_at,entities",
        }
        if since is not None:
            params["start_time"] = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        response = await self._request(token, "GET", f"/2/users/{user_id}/tweets", params=params)
        body = await self._parse(request.organisation_id, response)
        posts = body.get("data")
        for post in posts if isinstance(posts, list) else []:
            if not isinstance(post, dict) or not is_same_text(request.content["text"], post):
                continue
            post_id = post.get("id")
            if isinstance(post_id, str) and post_id.isdigit():
                log.info("x_post_found", item_id=str(request.item_id), post_id=post_id)
                return PublishResult(ref=post_id, url=_permalink(username, post_id))
        return None

    async def _request(self, token: str, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            return await self.rt.http.request(
                method,
                BASE_URL + path,
                headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT},
                timeout=REQUEST_TIMEOUT_SECONDS,
                **kwargs,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            # The request never reached X, so nothing happened there.
            raise TransientError(f"x is unreachable: {type(exc).__name__}") from None
        # Any other transport error (a read timeout) is left to propagate: X may have acted on
        # the request, so the outcome is unknown and recovery asks before retrying.

    async def _parse(self, organisation_id: uuid.UUID, response: httpx.Response) -> dict[str, Any]:
        """The JSON object of a successful response; otherwise the error it stands for."""
        status = response.status_code
        body = _problem(response)
        if response.is_success:
            return body
        title, detail = str(body.get("title") or ""), str(body.get("detail") or "")
        answer = f"{status} {title}".strip()
        message = f"x answered {answer}: {detail}" if detail else f"x answered {answer}"
        if status == 401:
            await self._expire(organisation_id)
            raise PermanentError(
                FailureCode.CONNECTION_EXPIRED,
                f"x rejected the access token ({answer}); connect X again",
            )
        if status == 429 and _USAGE_CAPPED in str(body.get("type") or ""):
            # Not a rate limit: no retry inside the grace window can pass a spending cap.
            raise PermanentError(FailureCode.CHANNEL_ERROR, message)
        if status == 429 or status >= 500:
            raise TransientError(message)
        raise PermanentError(FailureCode.CHANNEL_ERROR, message)

    async def _expire(self, organisation_id: uuid.UUID) -> None:
        """Mark the connection `expired`, in a transaction of its own: the caller is about to
        raise, and the mark must outlive that (FR-7)."""
        async with session_scope(self.rt.sessionmaker) as session:
            await connections.mark_expired(self.rt, session, organisation_id, ConnectionChannel.X)


def _problem(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _is_duplicate(response: httpx.Response) -> bool:
    """X's refusal of a post whose text the account posted a short time ago."""
    if response.status_code != 403:
        return False
    return _DUPLICATE in str(_problem(response).get("detail") or "").lower()


def _permalink(username: str | None, post_id: str) -> str:
    if username:
        return f"https://x.com/{username}/status/{post_id}"
    return f"https://x.com/i/web/status/{post_id}"
