"""The email channel (Resend): create a broadcast for the audience ID, then send it.

Architecture §11. Owner: Phase A.4.

Resend's API, as documented at resend.com/docs/api-reference on 2026-10-02:

- `POST /broadcasts` with `segment_id`, `from`, `subject`, `html`, `name` creates a draft and
  answers `{"object": "broadcast", "id": ...}`. Resend renamed audiences to segments: the ID the
  host supplies as `email_list_id` is sent as `segment_id`.
- `POST /broadcasts/{id}/send` sends it and answers `{"id": ...}`.
- `GET /broadcasts/{id}` gives its `status`: `draft`, `scheduled`, `queued`, `sent`, `canceled`.
- `GET /emails/metrics?broadcast_id=...` gives aggregate `totals` per metric.
- `{{{RESEND_UNSUBSCRIBE_URL}}}` in the body is the unsubscribe merge tag. Resend replaces it
  with the unsubscribe address of the recipient, so it goes in an `href`, not in the text.

Resend has no idempotency key for broadcasts, so exactly-once rests on the checkpoint: the
broadcast ID is saved before the send call, and every later attempt reads the broadcast's status
before it sends anything (EV-6). A draft is never delivered, so a create whose answer was lost
costs an unused draft at Resend, never a second send.

The adapter sends to a segment ID and nothing else: no request it makes names a recipient (D5).
"""

import hashlib
import re
import uuid
from datetime import UTC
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
from promotor.connections import service as connections
from promotor.db.session import session_scope
from promotor.runtime import Runtime
from promotor.schemas.enums import ChannelName, ConnectionChannel, FailureCode

log = structlog.get_logger(__name__)

BASE_URL = "https://api.resend.com"
# Resend rejects a request without a User-Agent (403, error 1010).
USER_AGENT = f"promo-tor/{__version__}"
REQUEST_TIMEOUT_SECONDS = 30.0

# promo-kit's placeholder, and what it becomes: the one change made to an approved body
# (architecture §5).
UNSUBSCRIBE_PLACEHOLDER = re.compile(r"(?<!\{)\{\{\s*unsubscribe\s*\}\}(?!\})")
UNSUBSCRIBE_MERGE_TAG = "{{{RESEND_UNSUBSCRIBE_URL}}}"
# The text of the link that a placeholder in the text of the body becomes, for each language.
# The language is the `lang` of the body's `html` element; any other body gets the default.
UNSUBSCRIBE_LINK_TEXT = {"en": "Unsubscribe", "es": "Cancelar la suscripción"}
DEFAULT_LANGUAGE = "en"
# A comment or a tag. A `>` in a quoted attribute value does not end the tag. A conditional
# comment (`<!--[if mso]>`) is not a comment here: some email clients show what is in it, so
# its opening and its end are tags and what is between them is mapped as the body is. A comment,
# a tag or a quoted value with no end goes to the end of the body, as it does in a browser;
# thus each `<` is read one time only, and the time for a body is in proportion to its length.
_TAG = re.compile(
    r"""(<!--(?:-?>|(?!\[if\b).*?(?:-->|\Z))"""
    r"""|<[A-Za-z/!](?:"[^"]*(?:"|\Z)|'[^']*(?:'|\Z)|[^'">])*(?:>|\Z))""",
    re.DOTALL,
)
_HTML_TAG = re.compile(r"<html(?![\w-])", re.IGNORECASE)
_LANG = re.compile(r"""(?<![\w-])lang\s*=\s*["']?([A-Za-z]+)""", re.IGNORECASE)
_ANCHOR_TAG = re.compile(r"</?a(?![\w-])", re.IGNORECASE)

# Resend refuses a broadcast whose `name` is longer than this (422 `validation_error`).
BROADCAST_NAME_MAX_LENGTH = 70
# How many characters of the hash of the idempotency key the name carries.
_NAME_DIGEST_LENGTH = 8

BROADCAST_ID = "broadcast_id"
# Resend has accepted the broadcast for delivery: it is going out, or will at its set time.
_ACCEPTED_STATUSES = frozenset({"queued", "sent", "scheduled"})
_NOT_SENT_STATUSES = frozenset({"draft"})

# Resend's response codes: `401` the key is missing, `403` the key is invalid. But two documented
# 403s say nothing about the key: a `validation_error` (an unverified domain, a contacts quota)
# and `email_above_quota`.
_KEY_REJECTED = frozenset(
    {"missing_api_key", "restricted_api_key", "suspended_api_key", "invalid_permission"}
)
_FORBIDDEN_FOR_ANOTHER_REASON = frozenset({"validation_error", "email_above_quota"})
_QUOTA_EXCEEDED = frozenset({"daily_quota_exceeded", "monthly_quota_exceeded"})

SOURCE = "resend"
# Counts only: the rates Resend also offers are not integers, and nothing here is per recipient.
METRICS = (
    "sent",
    "delivered",
    "bounced",
    "complained",
    "unsubscribed",
    "opened",
    "unique_opened",
    "clicked",
    "unique_clicked",
)


def unsubscribe_link_text(body_html: str) -> str:
    """The text of the unsubscribe link, in the language of the body."""
    language = DEFAULT_LANGUAGE
    for part in _TAG.split(body_html)[1::2]:
        if _HTML_TAG.match(part):
            found = _LANG.search(part)
            language = found.group(1).lower() if found else DEFAULT_LANGUAGE
            break
    return UNSUBSCRIBE_LINK_TEXT.get(language, UNSUBSCRIBE_LINK_TEXT[DEFAULT_LANGUAGE])


def map_unsubscribe(body_html: str) -> str:
    """The approved body with each unsubscribe placeholder of promo-kit mapped for Resend
    (D5). Nothing else changes.

    A placeholder in a tag (an `href`) becomes Resend's merge tag. A placeholder in the text
    becomes a short link to the merge tag, or only the text of the link when it is in an
    unsubscribe link already: an `a` element with the placeholder in its tag. Thus a recipient
    never sees the address as text, and each placeholder in the text gives a link that works.
    """
    text = unsubscribe_link_text(body_html)
    link = f'<a href="{UNSUBSCRIBE_MERGE_TAG}">{text}</a>'
    mapped, in_link = [], False
    # `split` with one group: the parts at even indexes are text, the others are tags.
    for index, part in enumerate(_TAG.split(body_html)):
        if index % 2:
            if _ANCHOR_TAG.match(part):
                in_link = bool(UNSUBSCRIBE_PLACEHOLDER.search(part))
            mapped.append(UNSUBSCRIBE_PLACEHOLDER.sub(UNSUBSCRIBE_MERGE_TAG, part))
        else:
            mapped.append(UNSUBSCRIBE_PLACEHOLDER.sub(text if in_link else link, part))
    return "".join(mapped)


def broadcast_name(request: PublishRequest) -> str:
    """The label of the broadcast in Resend's dashboard: the item ID, then a short hash of the
    idempotency key. The hash is different for each content version of the item. No code reads
    the name: `reconcile` finds the broadcast by the ID in the checkpoint."""
    digest = hashlib.sha256(request.idempotency_key.encode()).hexdigest()[:_NAME_DIGEST_LENGTH]
    return f"promo-tor {request.item_id} {digest}"[:BROADCAST_NAME_MAX_LENGTH]


class ResendEmailAdapter:
    channel = ChannelName.EMAIL

    def __init__(self, rt: Runtime) -> None:
        self.rt = rt

    async def validate(self, content: ItemContent) -> list[ConstraintViolation]:
        violations = []
        subject, body = content.get("subject"), content.get("body_html")
        if not isinstance(subject, str) or not subject.strip():
            violations.append(
                ConstraintViolation("subject_missing", "the email has no subject", "subject")
            )
        if not isinstance(body, str) or not body.strip():
            violations.append(
                ConstraintViolation("body_missing", "the email has no body", "body_html")
            )
        elif not UNSUBSCRIBE_PLACEHOLDER.search(body):
            violations.append(
                ConstraintViolation(
                    "unsubscribe_missing",
                    "the body has no {{unsubscribe}} placeholder",
                    "body_html",
                )
            )
        return violations

    async def publish(self, request: PublishRequest, checkpoint: Checkpoint) -> PublishResult:
        if not request.email_list_id:
            raise PermanentError(
                FailureCode.CONSTRAINT_VIOLATION, "the campaign has no email list ID to send to"
            )
        api_key, from_address = await self._connection(request.organisation_id)
        broadcast_id = checkpoint.data.get(BROADCAST_ID)
        if not broadcast_id:
            created = await self._call(
                request.organisation_id,
                api_key,
                "POST",
                "/broadcasts",
                json={
                    "segment_id": request.email_list_id,
                    "from": from_address,
                    "subject": request.content["subject"],
                    "html": map_unsubscribe(request.content["body_html"]),
                    # For staff looking at Resend's dashboard; recipients never see it.
                    "name": broadcast_name(request),
                },
            )
            broadcast_id = _broadcast_id(created)
            # Saved before the send: from here on a retry finds this broadcast, not a new one.
            await checkpoint.save(**{BROADCAST_ID: broadcast_id})
        await self._call(
            request.organisation_id, api_key, "POST", f"/broadcasts/{broadcast_id}/send"
        )
        log.info("email_broadcast_sent", item_id=str(request.item_id), broadcast_id=broadcast_id)
        return PublishResult(ref=broadcast_id)

    async def reconcile(
        self, request: PublishRequest, checkpoint: Checkpoint
    ) -> PublishResult | None:
        broadcast_id = checkpoint.data.get(BROADCAST_ID)
        if not broadcast_id:
            # No broadcast was recorded, so none was sent: only a recorded one is ever sent.
            return None
        api_key, _ = await self._connection(request.organisation_id)
        response = await self._request(api_key, "GET", f"/broadcasts/{broadcast_id}")
        if response.status_code == 404:
            # Only a draft can be deleted at Resend, so it was never sent. Start again.
            await checkpoint.save(**{BROADCAST_ID: None})
            return None
        broadcast = await self._parse(request.organisation_id, response)
        status = broadcast.get("status")
        if status in _ACCEPTED_STATUSES:
            return PublishResult(ref=broadcast_id)
        if status in _NOT_SENT_STATUSES:
            return None
        if status == "canceled":
            raise PermanentError(
                FailureCode.CHANNEL_ERROR,
                "the broadcast was cancelled at Resend while it was being delivered",
            )
        # An unknown status: neither confirm a send nor risk a second one.
        raise TransientError(f"resend reports an unrecognised broadcast status: {status!r}")

    async def fetch_metrics(self, published: PublishedRef) -> MetricSample | None:
        api_key, _ = await self._connection(published.organisation_id)
        body = await self._call(
            published.organisation_id,
            api_key,
            "GET",
            "/emails/metrics",
            params={
                "broadcast_id": published.ref,
                "metrics": ",".join(METRICS),
                "start_date": published.published_at.astimezone(UTC).date().isoformat(),
            },
        )
        totals = body.get("totals")
        if not isinstance(totals, dict):
            return None
        # Whole-broadcast totals of the metrics asked for; anything else is dropped (EV-10).
        metrics = {
            name: totals[name]
            for name in METRICS
            if isinstance(totals.get(name), int) and not isinstance(totals[name], bool)
        }
        if not metrics:
            return None
        return MetricSample(source=SOURCE, metrics=metrics, collected_at=self.rt.clock.now())

    # --- Resend ---------------------------------------------------------------------------

    async def _connection(self, organisation_id: uuid.UUID) -> tuple[str, str]:
        """The organisation's API key and from-address."""
        async with self.rt.sessionmaker() as session:
            connection, credentials = await connections.load_credentials(
                self.rt, session, organisation_id, ConnectionChannel.EMAIL
            )
        api_key, from_address = credentials.get("api_key"), connection.settings.get("from_address")
        if not api_key or not from_address:
            raise PermanentError(
                FailureCode.CONNECTION_MISSING, "the email connection is incomplete"
            )
        return api_key, from_address

    async def _request(self, api_key: str, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            return await self.rt.http.request(
                method,
                BASE_URL + path,
                headers={"Authorization": f"Bearer {api_key}", "User-Agent": USER_AGENT},
                timeout=REQUEST_TIMEOUT_SECONDS,
                **kwargs,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            # The request never reached Resend, so nothing happened there.
            raise TransientError(f"resend is unreachable: {type(exc).__name__}") from None
        # Any other transport error (a read timeout) is left to propagate: Resend may have
        # acted on the request, so the outcome is unknown and recovery asks before retrying.

    async def _call(
        self, organisation_id: uuid.UUID, api_key: str, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        response = await self._request(api_key, method, path, **kwargs)
        return await self._parse(organisation_id, response)

    async def _parse(self, organisation_id: uuid.UUID, response: httpx.Response) -> dict[str, Any]:
        """The JSON object of a successful response; otherwise the error it stands for."""
        status = response.status_code
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            body = {}
        if response.is_success:
            return body
        name, message = str(body.get("name") or ""), str(body.get("message") or "")
        answer = f"{status} {name}".strip()
        detail = f"resend answered {answer}: {message}" if message else f"resend answered {answer}"
        if _key_rejected(status, name):
            await self._expire(organisation_id)
            raise PermanentError(
                FailureCode.CONNECTION_EXPIRED,
                f"resend rejected the API key ({answer}); connect email again",
            )
        if name in _QUOTA_EXCEEDED:
            raise PermanentError(FailureCode.CHANNEL_ERROR, detail)
        if status in (409, 429) or status >= 500:
            raise TransientError(detail)
        raise PermanentError(FailureCode.CHANNEL_ERROR, detail)

    async def _expire(self, organisation_id: uuid.UUID) -> None:
        """Mark the connection `expired`, in a transaction of its own: the caller is about to
        raise, and the mark must outlive that (FR-7)."""
        async with session_scope(self.rt.sessionmaker) as session:
            await connections.mark_expired(
                self.rt, session, organisation_id, ConnectionChannel.EMAIL
            )


def _key_rejected(status: int, name: str) -> bool:
    if status == 401 or name in _KEY_REJECTED:
        return True
    return status == 403 and name not in _FORBIDDEN_FOR_ANOTHER_REASON


def _broadcast_id(body: dict[str, Any]) -> str:
    broadcast_id = body.get("id")
    if not isinstance(broadcast_id, str) or not broadcast_id:
        # Resend may or may not have made a draft; a draft is never delivered, so try again.
        raise TransientError("resend created a broadcast without returning its ID")
    return broadcast_id
