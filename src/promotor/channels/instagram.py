"""The Instagram channel: create a media container from the public JPEG URL, then publish it.

Architecture §11. Owner: Phase A.6.

The Instagram API with Instagram Login, as documented at
developers.facebook.com/docs/instagram-platform on 2026-10-03 (host `graph.instagram.com`):

- `POST /<IG_ID>/media` with `{"image_url": ..., "caption": ...}` creates a media container and
  answers `{"id": ...}`. Instagram downloads the image itself, so the URL must be public. JPEG is
  the only image format; the aspect ratio must be from 4:5 to 1.91:1 and the file at most 8 MiB.
  A caption is at most 2,200 characters, 30 hashtags and 20 @ mentions.
- `GET /<CONTAINER_ID>?fields=status_code,status` gives `IN_PROGRESS`, `FINISHED`, `PUBLISHED`,
  `ERROR` or `EXPIRED`. A container that is not published in 24 hours expires.
- `POST /<IG_ID>/media_publish` with `{"creation_id": ...}` publishes the container and answers
  with the media ID.
- `GET /<IG_ID>/content_publishing_limit?fields=quota_usage,config` gives how many posts the
  account published through the API in the last 24 hours, and the limit. The guide gives the
  limit as 100 and the reference page as 50, so the adapter uses the number the API returns.
- `GET /<MEDIA_ID>?fields=permalink` gives the post's permalink.
- `GET /<IG_ID>/media?fields=id,caption,permalink,timestamp` lists the account's media, newest
  first, with `since` for a lower time bound.
- `GET /<MEDIA_ID>/insights?metric=...` gives aggregate insights for a post.
- Errors are `{"error": {"message", "type", "code", "error_subcode", ...}}`. Code `190` (or
  `102`) means the token is not accepted. Code `9` with subcode `2207042` means the publishing
  limit is reached; codes `4`, `17`, `32`, `341`, `613` are rate limits; `1` and `2` pass.

Instagram has no idempotency key. Exactly-once rests on the checkpoint (EV-6): the container ID
is saved before the container is published, and every later attempt reads the container's status
before it does anything. A container can be published once, so a `PUBLISHED` container is never
published again: its post is looked up among the account's media. A container whose creation
answer was lost is never published, because only a recorded container is. It expires unused.

The adapter sends the approved text as the caption and the JPEG derivative of the approved
poster as the image, and nothing else (architecture §5).
"""

import asyncio
import io
import re
import unicodedata
import uuid
from datetime import datetime, timedelta
from typing import Any, TypeGuard

import httpx
import structlog
from PIL import Image
from sqlalchemy import select

from promotor import __version__
from promotor.channels.base import (
    ChannelError,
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
from promotor.db.models import Blob
from promotor.db.session import session_scope
from promotor.hosting import poster
from promotor.hosting.store import AssetStoreError, AssetStoreNotConfigured
from promotor.runtime import Runtime
from promotor.schemas.enums import ChannelName, ConnectionChannel, FailureCode, OAuthChannel

log = structlog.get_logger(__name__)

BASE_URL = f"{oauth.INSTAGRAM_GRAPH_URL}/{oauth.INSTAGRAM_API_VERSION}"
USER_AGENT = f"promo-tor/{__version__}"
REQUEST_TIMEOUT_SECONDS = 30.0

# --- Instagram's limits (EV-8) -----------------------------------------------------------------

MAX_CAPTION_LENGTH = 2200
MAX_HASHTAGS = 30
MAX_MENTIONS = 20
MAX_IMAGE_BYTES = 8 * 1024 * 1024
# The aspect ratio (width : height) must be from 4:5 to 1.91:1.
_MIN_ASPECT = (4, 5)
_MAX_ASPECT = (191, 100)

_HASHTAG = re.compile(r"#\w+")
_MENTION = re.compile(r"(?<!\w)@\w+")


def caption_length(text: str) -> int:
    """The length Instagram counts against its limit of 2,200. Instagram does not say how it
    counts a character outside the basic plane (most emoji), so each counts as 2: text that
    passes here is within the limit however Instagram counts."""
    return len(text.encode("utf-16-le")) // 2


def caption_violations(text: Any) -> list[ConstraintViolation]:
    if not isinstance(text, str) or not text.strip():
        return [ConstraintViolation("text_missing", "the post has no caption", "text")]
    violations = []
    length = caption_length(text)
    if length > MAX_CAPTION_LENGTH:
        violations.append(
            ConstraintViolation(
                "text_too_long",
                f"the caption is {length} characters; Instagram allows {MAX_CAPTION_LENGTH}",
                "text",
            )
        )
    for code, pattern, limit, name in (
        ("too_many_hashtags", _HASHTAG, MAX_HASHTAGS, "hashtags"),
        ("too_many_mentions", _MENTION, MAX_MENTIONS, "@ mentions"),
    ):
        count = len(pattern.findall(text))
        if count > limit:
            violations.append(
                ConstraintViolation(
                    code, f"the caption has {count} {name}; Instagram allows {limit}", "text"
                )
            )
    return violations


def poster_violations(data: bytes) -> list[ConstraintViolation]:
    """What stops the stored poster from being an Instagram image: it must convert to a JPEG
    within Instagram's size and aspect-ratio range."""
    try:
        jpeg = poster.to_jpeg(data)
        with Image.open(io.BytesIO(jpeg)) as image:
            width, height = image.size
    except (OSError, ValueError, Image.DecompressionBombError):
        return [
            ConstraintViolation(
                "poster_unreadable", "the poster cannot be converted to a JPEG", "poster_sha256"
            )
        ]
    violations = []
    if len(jpeg) > MAX_IMAGE_BYTES:
        violations.append(
            ConstraintViolation(
                "poster_too_large",
                f"the poster is {len(jpeg)} bytes as a JPEG; Instagram allows {MAX_IMAGE_BYTES}",
                "poster_sha256",
            )
        )
    too_tall = width * _MIN_ASPECT[1] < height * _MIN_ASPECT[0]
    too_wide = width * _MAX_ASPECT[1] > height * _MAX_ASPECT[0]
    if too_tall or too_wide:
        violations.append(
            ConstraintViolation(
                "poster_aspect_ratio",
                f"the poster is {width}x{height}; Instagram allows an aspect ratio from 4:5 "
                "to 1.91:1",
                "poster_sha256",
            )
        )
    return violations


# --- The checkpoint ----------------------------------------------------------------------------

# The first attempt's time (ISO 8601), saved before anything is sent.
ATTEMPTED_AT = "attempted_at"
# The media container, saved before it is published.
CONTAINER_ID = "container_id"
# The published post, saved before its permalink is read.
MEDIA_ID = "media_id"

IN_PROGRESS = "IN_PROGRESS"
FINISHED = "FINISHED"
PUBLISHED = "PUBLISHED"
ERROR = "ERROR"
EXPIRED = "EXPIRED"

# How often the container's status is read while Instagram prepares the image, and the wait
# between two reads. A container that is still not ready is tried again on the next tick.
STATUS_POLLS = 5
STATUS_POLL_INTERVAL_SECONDS = 2.0

# Instagram's clock and ours may differ by this much.
_CLOCK_SKEW = timedelta(minutes=5)
_SEARCH_PAGE_SIZE = 50

# --- Errors ------------------------------------------------------------------------------------

_TOKEN_REJECTED = frozenset({102, 190})
_RATE_LIMITED = frozenset({4, 17, 32, 341, 613})
_PASSING = frozenset({1, 2})
_PUBLISHING_LIMIT_REACHED = 2207042
_MEDIA_NOT_READY = 2207027
# "Object does not exist": the code and subcode of a Graph object that is gone.
_NO_SUCH_OBJECT = (100, 33)

# --- Metrics -----------------------------------------------------------------------------------

SOURCE = "instagram"
# Instagram's aggregate insights for a feed post. Nothing here is about one viewer.
METRICS = ("views", "reach", "likes", "comments", "shares", "saved", "total_interactions")


class InstagramAdapter:
    channel = ChannelName.INSTAGRAM

    def __init__(self, rt: Runtime) -> None:
        self.rt = rt

    async def validate(self, content: ItemContent) -> list[ConstraintViolation]:
        violations = caption_violations(content.get("text"))
        sha256 = content.get("poster_sha256")
        if not isinstance(sha256, str) or not sha256:
            violations.append(_poster_missing("the post has no poster"))
            return violations
        async with self.rt.sessionmaker() as session:
            data = await session.scalar(select(Blob.data).where(Blob.sha256 == sha256))
        if data is None:
            violations.append(_poster_missing("the post's poster is not stored"))
            return violations
        return violations + await asyncio.to_thread(poster_violations, data)

    async def publish(self, request: PublishRequest, checkpoint: Checkpoint) -> PublishResult:
        organisation_id = request.organisation_id
        token, ig_id = await self._connection(organisation_id)
        media_id = checkpoint.data.get(MEDIA_ID)
        if media_id:
            # Published by an earlier attempt: only the permalink is still to be read.
            return await self._result(organisation_id, token, media_id)

        container_id = checkpoint.data.get(CONTAINER_ID)
        if not container_id:
            await self._check_publishing_limit(organisation_id, token, ig_id)
            image_url = await self._public_jpeg(request)
            if not checkpoint.data.get(ATTEMPTED_AT):
                await checkpoint.save(**{ATTEMPTED_AT: self.rt.clock.now().isoformat()})
            created = await self._call(
                organisation_id,
                token,
                "POST",
                f"/{ig_id}/media",
                json={"image_url": image_url, "caption": request.content["text"]},
            )
            container_id = _object_id(created)
            if container_id is None:
                # Instagram may or may not have made a container; an unpublished container is
                # never a post, so try again.
                raise TransientError("instagram created a container without returning its ID")
            # Saved before the publish call: from here on a retry finds this container, not a
            # new one.
            await checkpoint.save(**{CONTAINER_ID: container_id})
            log.info(
                "instagram_container_created",
                item_id=str(request.item_id),
                container_id=container_id,
            )

        status = await self._wait_until_ready(organisation_id, token, container_id, checkpoint)
        if status == PUBLISHED:
            # A container is published once. Its post is on the account already.
            return await self._find_published(request, token, ig_id, checkpoint)

        published = await self._call(
            organisation_id,
            token,
            "POST",
            f"/{ig_id}/media_publish",
            json={"creation_id": container_id},
        )
        media_id = _object_id(published)
        if media_id is None:
            # Instagram published without naming the post: the next attempt finds it.
            raise TransientError("instagram published a container without returning the media ID")
        await checkpoint.save(**{MEDIA_ID: media_id})
        log.info("instagram_post_published", item_id=str(request.item_id), media_id=media_id)
        return await self._result(organisation_id, token, media_id)

    async def reconcile(
        self, request: PublishRequest, checkpoint: Checkpoint
    ) -> PublishResult | None:
        media_id, container_id = checkpoint.data.get(MEDIA_ID), checkpoint.data.get(CONTAINER_ID)
        if not media_id and not container_id:
            # No container was recorded, so none was published: only a recorded one ever is.
            return None
        token, ig_id = await self._connection(request.organisation_id)
        if media_id:
            return await self._result(request.organisation_id, token, media_id)
        status, _ = await self._container_status(request.organisation_id, token, str(container_id))
        if status == PUBLISHED:
            return await self._find_published(request, token, ig_id, checkpoint)
        if status == EXPIRED:
            # Instagram also answers this way for a container it can no longer show. Before
            # `publish` replaces the container, make sure that it did not become a post.
            return await self._find(request, token, ig_id, checkpoint)
        if status in (IN_PROGRESS, FINISHED, ERROR):
            # Not published. `publish` continues from the container, or replaces it.
            return None
        # An unknown status: neither confirm a post nor risk a second one.
        raise TransientError(f"instagram reports an unrecognised container status: {status!r}")

    async def fetch_metrics(self, published: PublishedRef) -> MetricSample | None:
        if not published.ref.isdigit():
            return None
        token, _ = await self._connection(published.organisation_id)
        response = await self._request(
            token, "GET", f"/{published.ref}/insights", params={"metric": ",".join(METRICS)}
        )
        if _is_missing(response):
            # The post was deleted at Instagram.
            return None
        body = await self._parse(published.organisation_id, response)
        rows = body.get("data")
        metrics: dict[str, int] = {}
        for row in rows if isinstance(rows, list) else []:
            # The totals of the metrics asked for; anything else is dropped (EV-10).
            name, value = _insight(row)
            if name in METRICS and value is not None:
                metrics[name] = value
        if not metrics:
            # Instagram gives an empty list, not zeros, until it has insights for the post.
            return None
        return MetricSample(source=SOURCE, metrics=metrics, collected_at=self.rt.clock.now())

    # --- Instagram --------------------------------------------------------------------------

    async def _connection(self, organisation_id: uuid.UUID) -> tuple[str, str]:
        """The organisation's access token and the Instagram account's ID."""
        connection, credentials = await oauth.fresh_credentials(
            self.rt, organisation_id, OAuthChannel.INSTAGRAM
        )
        token, ig_id = credentials.get("access_token"), connection.settings.get("user_id")
        if not token or not isinstance(ig_id, str) or not ig_id.isdigit():
            raise PermanentError(
                FailureCode.CONNECTION_MISSING, "the Instagram connection is incomplete"
            )
        return token, ig_id

    async def _public_jpeg(self, request: PublishRequest) -> str:
        """The public URL of the JPEG derivative of the approved poster (FR-9)."""
        sha256 = request.content.get("poster_sha256")
        if not sha256:
            raise PermanentError(FailureCode.CONSTRAINT_VIOLATION, "the post has no poster")
        try:
            async with session_scope(self.rt.sessionmaker) as session:
                return await poster.ensure_public_jpeg(self.rt, session, sha256)
        except poster.PosterNotFound:
            raise PermanentError(
                FailureCode.CONSTRAINT_VIOLATION, "the post's poster is not stored"
            ) from None
        except AssetStoreNotConfigured as exc:
            raise PermanentError(FailureCode.CHANNEL_ERROR, str(exc)) from None
        except AssetStoreError as exc:
            raise TransientError(f"the asset store is unavailable: {exc}") from None

    async def _check_publishing_limit(
        self, organisation_id: uuid.UUID, token: str, ig_id: str
    ) -> None:
        """Stop before a container is made if the account is at Instagram's publishing limit
        (FR-11). Instagram enforces the limit itself too, so a check that cannot be made does
        not stop the publish."""
        response = await self._request(
            token,
            "GET",
            f"/{ig_id}/content_publishing_limit",
            params={"fields": "quota_usage,config"},
        )
        try:
            body = await self._parse(organisation_id, response)
        except PermanentError as exc:
            if exc.failure_code == FailureCode.CONNECTION_EXPIRED:
                raise
            log.warning("instagram_publishing_limit_unknown", error=str(exc))
            return
        rows = body.get("data")
        row = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else {}
        usage, config = row.get("quota_usage"), row.get("config")
        total = config.get("quota_total") if isinstance(config, dict) else None
        if not _is_count(usage) or not _is_count(total):
            return
        if usage >= total:
            raise TransientError(
                f"the Instagram account is at its publishing limit ({usage} of {total} posts "
                "in 24 hours)"
            )

    async def _container_status(
        self, organisation_id: uuid.UUID, token: str, container_id: str
    ) -> tuple[str | None, str]:
        """The container's `status_code`, and Instagram's description of it. A container that
        Instagram no longer has counts as `EXPIRED`."""
        response = await self._request(
            token, "GET", f"/{container_id}", params={"fields": "status_code,status"}
        )
        if _is_missing(response):
            return EXPIRED, "the container does not exist"
        body = await self._parse(organisation_id, response)
        status = body.get("status_code")
        return (status if isinstance(status, str) else None), str(body.get("status") or "")

    async def _wait_until_ready(
        self, organisation_id: uuid.UUID, token: str, container_id: str, checkpoint: Checkpoint
    ) -> str:
        """Read the container's status until it can be published. Returns `FINISHED` or
        `PUBLISHED`; anything else is raised."""
        for poll in range(STATUS_POLLS):
            if poll:
                await asyncio.sleep(STATUS_POLL_INTERVAL_SECONDS)
            status, detail = await self._container_status(organisation_id, token, container_id)
            if status in (FINISHED, PUBLISHED):
                return status
            if status == EXPIRED:
                # Never published, and it cannot be now: the next attempt makes a new one.
                await checkpoint.save(**{CONTAINER_ID: None})
                raise TransientError("the Instagram container expired before it was published")
            if status == ERROR:
                # Forgotten, so that a later attempt (a reschedule) starts from a new one.
                await checkpoint.save(**{CONTAINER_ID: None})
                reason = f": {detail}" if detail else ""
                raise PermanentError(
                    FailureCode.CHANNEL_ERROR, f"instagram could not process the image{reason}"
                )
            if status != IN_PROGRESS:
                raise TransientError(
                    f"instagram reports an unrecognised container status: {status!r}"
                )
        raise TransientError("instagram has not finished preparing the image yet")

    async def _find_published(
        self, request: PublishRequest, token: str, ig_id: str, checkpoint: Checkpoint
    ) -> PublishResult:
        """The post a published container made. The answer to the publish call was lost, and
        Instagram does not say which post a container became."""
        found = await self._find(request, token, ig_id, checkpoint)
        if found is None:
            # Published, but not listed yet: neither record a post without its ID nor make
            # another.
            raise TransientError("instagram published the container but does not list the post yet")
        return found

    async def _find(
        self, request: PublishRequest, token: str, ig_id: str, checkpoint: Checkpoint
    ) -> PublishResult | None:
        """The account's media with the approved caption, created since the first attempt."""
        params = {"fields": "id,caption,permalink,timestamp", "limit": str(_SEARCH_PAGE_SIZE)}
        since = _since(checkpoint.data.get(ATTEMPTED_AT))
        if since is not None:
            params["since"] = str(int(since.timestamp()))
        body = await self._call(
            request.organisation_id, token, "GET", f"/{ig_id}/media", params=params
        )
        rows = body.get("data")
        for media in rows if isinstance(rows, list) else []:
            if not isinstance(media, dict) or not _is_same_caption(
                request.content["text"], media.get("caption")
            ):
                continue
            created_at = _timestamp(media.get("timestamp"))
            if since is not None and (created_at is None or created_at < since):
                continue
            media_id = _object_id(media)
            if media_id is None:
                continue
            await checkpoint.save(**{MEDIA_ID: media_id})
            log.info("instagram_post_found", item_id=str(request.item_id), media_id=media_id)
            permalink = media.get("permalink")
            return PublishResult(
                ref=media_id, url=permalink if isinstance(permalink, str) else None
            )
        return None

    async def _result(self, organisation_id: uuid.UUID, token: str, media_id: str) -> PublishResult:
        """The published post with its permalink (FR-11). The post is published whether or not
        the permalink can be read, so a failed read never fails the item."""
        permalink = None
        try:
            body = await self._call(
                organisation_id, token, "GET", f"/{media_id}", params={"fields": "permalink"}
            )
        except ChannelError as exc:
            log.warning("instagram_permalink_unavailable", media_id=media_id, error=str(exc))
        else:
            permalink = body.get("permalink")
        return PublishResult(ref=media_id, url=permalink if isinstance(permalink, str) else None)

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
            # The request never reached Instagram, so nothing happened there.
            raise TransientError(f"instagram is unreachable: {type(exc).__name__}") from None
        # Any other transport error (a read timeout) is left to propagate: Instagram may have
        # acted on the request, so the outcome is unknown and recovery asks before retrying.

    async def _call(
        self, organisation_id: uuid.UUID, token: str, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        response = await self._request(token, method, path, **kwargs)
        return await self._parse(organisation_id, response)

    async def _parse(self, organisation_id: uuid.UUID, response: httpx.Response) -> dict[str, Any]:
        """The JSON object of a successful response; otherwise the error it stands for."""
        status = response.status_code
        body = _json(response)
        if response.is_success:
            return body
        error = _error(response)
        code, subcode = error.get("code"), error.get("error_subcode")
        codes = f" (code {code}/{subcode})" if subcode else f" (code {code})" if code else ""
        answer = f"{status} {error.get('type') or ''}".strip() + codes
        text = str(error.get("message") or "")
        message = f"instagram answered {answer}: {text}" if text else f"instagram answered {answer}"
        if code in _TOKEN_REJECTED or status == 401:
            await self._expire(organisation_id)
            raise PermanentError(
                FailureCode.CONNECTION_EXPIRED,
                f"instagram rejected the access token ({answer}); connect Instagram again",
            )
        if subcode == _PUBLISHING_LIMIT_REACHED or code in _RATE_LIMITED or status == 429:
            # Over a limit (FR-11): tried again within the grace window.
            raise TransientError(message)
        passing = code in _PASSING or subcode == _MEDIA_NOT_READY
        if passing or error.get("is_transient") is True or status >= 500:
            raise TransientError(message)
        raise PermanentError(FailureCode.CHANNEL_ERROR, message)

    async def _expire(self, organisation_id: uuid.UUID) -> None:
        """Mark the connection `expired`, in a transaction of its own: the caller is about to
        raise, and the mark must outlive that (FR-7)."""
        async with session_scope(self.rt.sessionmaker) as session:
            await connections.mark_expired(
                self.rt, session, organisation_id, ConnectionChannel.INSTAGRAM
            )


def _poster_missing(message: str) -> ConstraintViolation:
    return ConstraintViolation("poster_missing", message, "poster_sha256")


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _error(response: httpx.Response) -> dict[str, Any]:
    error = _json(response).get("error")
    return error if isinstance(error, dict) else {}


def _is_missing(response: httpx.Response) -> bool:
    """Instagram's answer for an object it does not have (or no longer has)."""
    if response.status_code == 404:
        return True
    error = _error(response)
    return (error.get("code"), error.get("error_subcode")) == _NO_SUCH_OBJECT


def _is_count(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _object_id(body: dict[str, Any]) -> str | None:
    """The `id` of a Graph object: a string of digits."""
    object_id = body.get("id")
    return object_id if isinstance(object_id, str) and object_id.isdigit() else None


def _insight(row: Any) -> tuple[str | None, int | None]:
    """One insight's name and its total."""
    if not isinstance(row, dict):
        return None, None
    values = row.get("values")
    first = values[0] if isinstance(values, list) and values else None
    value = first.get("value") if isinstance(first, dict) else None
    name = row.get("name")
    return (name if isinstance(name, str) else None), (value if _is_count(value) else None)


def _is_same_caption(approved: str, caption: Any) -> bool:
    """Whether a caption Instagram lists is the approved text. Instagram may store the text in
    another Unicode form, or without the white space at its ends."""
    if not isinstance(caption, str):
        return False
    return (
        unicodedata.normalize("NFC", caption).strip()
        == unicodedata.normalize("NFC", approved).strip()
    )


def _since(attempted_at: Any) -> datetime | None:
    if not isinstance(attempted_at, str):
        return None
    return datetime.fromisoformat(attempted_at) - _CLOCK_SKEW


def _timestamp(value: Any) -> datetime | None:
    """Instagram's media timestamp, for example `2026-10-03T09:30:00+0000`."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return None
