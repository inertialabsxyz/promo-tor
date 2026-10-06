"""`ApiClient`: the console's one client of the public API (architecture §20.1).

No other console module calls the api. There is one method for each call in the tables of
architecture §20.3 and §20.4, and each takes and returns the models of `schemas/`, so a change to
the contract fails the console's type-check. An error answer becomes `ApiError`.
"""

import copy
import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Self, TypeVar
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ValidationError

from promotor.schemas import (
    ApproveRequest,
    CampaignCreateRequest,
    CampaignListResponse,
    CampaignResponse,
    CancelPendingResponse,
    ConnectionListResponse,
    ConnectionResponse,
    EditContentRequest,
    EmailConnectionRequest,
    ErrorResponse,
    EventChangeRequest,
    EventChangeResponse,
    ItemResponse,
    OAuthStartResponse,
    ProposalAcceptRequest,
    ProposalListResponse,
    ProposalRejectRequest,
    ProposalResponse,
    RegenerateRequest,
    SalesSnapshotRequest,
    SalesSnapshotResponse,
    ScheduleRequest,
)
from promotor.schemas.enums import AssetName, ConnectionChannel, OAuthChannel, ProposalStatus
from promotor.signing import SIGNATURE_HEADER, sign

API_PREFIX = "/v1"
ACTOR_HEADER = "X-Actor"
# Creating a campaign waits for promo-kit, for which the api allows 120 seconds (§15).
TIMEOUT_SECONDS = 150.0
CONNECT_TIMEOUT_SECONDS = 10.0

log = logging.getLogger(__name__)

_Model = TypeVar("_Model", bound=BaseModel)
Id = uuid.UUID | str


class ApiError(Exception):
    """The api refused a call, or did not answer as the contract says.

    `status`, `code` and `details` are the api's (architecture §7). When the api gave no usable
    answer, the status is `503` (`api_unreachable`) or `502` (`unexpected_response`).
    """

    def __init__(self, status: int, code: str, details: Any = None) -> None:
        super().__init__(f"{status} {code}")
        self.status = status
        self.code = code
        self.details = details

    @property
    def try_again(self) -> bool:
        """True for a `502` and a `503`: promo-kit, a platform or the api itself did not answer,
        so the same action can succeed later (architecture §20.3, "Errors")."""
        return self.status in (502, 503)


@dataclass(frozen=True)
class Blob:
    """A poster image as the api serves it."""

    data: bytes
    content_type: str


class ApiClient:
    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        inbound_webhook_secret: str,
        now: Callable[[], datetime],
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + API_PREFIX,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=httpx.Timeout(TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
            transport=transport,
        )
        self._webhook_secret = inbound_webhook_secret
        self._now = now
        self._actor: str | None = None

    def for_tester(self, name: str) -> Self:
        """This client, with the tester's name as the `X-Actor` of each call (§19 item 53)."""
        bound = copy.copy(self)
        bound._actor = name
        return bound

    async def aclose(self) -> None:
        await self._http.aclose()

    # --- Campaigns (§20.3) --------------------------------------------------------------------

    async def list_campaigns(self, *, host_event_ref: str | None = None) -> CampaignListResponse:
        params = {"host_event_ref": host_event_ref} if host_event_ref is not None else None
        response = await self._call("GET", "/campaigns", params=params)
        return _parse(CampaignListResponse, response)

    async def create_campaign(self, body: CampaignCreateRequest) -> CampaignResponse:
        response = await self._call("POST", "/campaigns", body=_encode(body))
        return _parse(CampaignResponse, response)

    async def get_campaign(self, campaign_id: Id) -> CampaignResponse:
        response = await self._call("GET", f"/campaigns/{_segment(campaign_id)}")
        return _parse(CampaignResponse, response)

    async def get_blob(self, sha256: str) -> Blob:
        response = await self._call("GET", f"/blobs/{_segment(sha256)}")
        content_type = response.headers.get("Content-Type", "application/octet-stream")
        return Blob(data=response.content, content_type=content_type)

    async def edit_content(self, item_id: Id, body: EditContentRequest) -> ItemResponse:
        path = f"/items/{_segment(item_id)}/content"
        return _parse(ItemResponse, await self._call("PUT", path, body=_encode(body)))

    async def regenerate(
        self, campaign_id: Id, asset: AssetName, body: RegenerateRequest
    ) -> CampaignResponse:
        path = f"/campaigns/{_segment(campaign_id)}/assets/{_segment(asset.value)}/regenerate"
        return _parse(CampaignResponse, await self._call("POST", path, body=_encode(body)))

    async def approve(self, item_id: Id, body: ApproveRequest) -> ItemResponse:
        """Approve an item. The body is what the page showed; this method changes nothing in it."""
        path = f"/items/{_segment(item_id)}/approve"
        return _parse(ItemResponse, await self._call("POST", path, body=_encode(body)))

    async def set_schedule(self, item_id: Id, body: ScheduleRequest) -> ItemResponse:
        """Set a slot or, with `publish_now`, publish now."""
        path = f"/items/{_segment(item_id)}/schedule"
        return _parse(ItemResponse, await self._call("PUT", path, body=_encode(body)))

    async def pause_item(self, item_id: Id) -> ItemResponse:
        return _parse(ItemResponse, await self._call("POST", f"/items/{_segment(item_id)}/pause"))

    async def resume_item(self, item_id: Id) -> ItemResponse:
        return _parse(ItemResponse, await self._call("POST", f"/items/{_segment(item_id)}/resume"))

    async def cancel_item(self, item_id: Id) -> ItemResponse:
        return _parse(ItemResponse, await self._call("POST", f"/items/{_segment(item_id)}/cancel"))

    async def cancel_pending_for_event(self, host_event_ref: str) -> CancelPendingResponse:
        """The kill switch for one event."""
        path = f"/events/{_segment(host_event_ref)}/cancel-pending"
        return _parse(CancelPendingResponse, await self._call("POST", path))

    # --- Connections (§20.3) ------------------------------------------------------------------

    async def list_connections(self) -> ConnectionListResponse:
        return _parse(ConnectionListResponse, await self._call("GET", "/connections"))

    async def connect_email(self, body: EmailConnectionRequest) -> ConnectionResponse:
        # A dump of the model masks the `SecretStr`; the api needs the key itself.
        raw = json.dumps(
            {"api_key": body.api_key.get_secret_value(), "from_address": body.from_address}
        ).encode("utf-8")
        return _parse(ConnectionResponse, await self._call("PUT", "/connections/email", body=raw))

    async def oauth_start(self, channel: OAuthChannel) -> OAuthStartResponse:
        path = f"/connections/{_segment(channel.value)}/oauth/start"
        return _parse(OAuthStartResponse, await self._call("POST", path))

    async def disconnect(self, channel: ConnectionChannel) -> None:
        await self._call("DELETE", f"/connections/{_segment(channel.value)}")

    # --- Proposals (§20.3) --------------------------------------------------------------------

    async def list_proposals(
        self, campaign_id: Id, *, status: ProposalStatus | None = None
    ) -> ProposalListResponse:
        params = {"status": status.value} if status is not None else None
        path = f"/campaigns/{_segment(campaign_id)}/proposals"
        return _parse(ProposalListResponse, await self._call("GET", path, params=params))

    async def accept_proposal(
        self, proposal_id: Id, body: ProposalAcceptRequest
    ) -> ProposalResponse:
        """Accept a proposal. The body is what the page showed; this method changes nothing."""
        path = f"/proposals/{_segment(proposal_id)}/accept"
        return _parse(ProposalResponse, await self._call("POST", path, body=_encode(body)))

    async def reject_proposal(
        self, proposal_id: Id, body: ProposalRejectRequest
    ) -> ProposalResponse:
        path = f"/proposals/{_segment(proposal_id)}/reject"
        return _parse(ProposalResponse, await self._call("POST", path, body=_encode(body)))

    # --- Host stand-in: the signed webhooks (§20.4) -------------------------------------------

    async def send_event_change(
        self, host_event_ref: str, body: EventChangeRequest
    ) -> EventChangeResponse:
        path = f"/events/{_segment(host_event_ref)}/changes"
        response = await self._call("POST", path, body=_encode(body), signed=True)
        return _parse(EventChangeResponse, response)

    async def send_sales(
        self, host_event_ref: str, body: SalesSnapshotRequest
    ) -> SalesSnapshotResponse:
        path = f"/events/{_segment(host_event_ref)}/sales"
        response = await self._call("POST", path, body=_encode(body), signed=True)
        return _parse(SalesSnapshotResponse, response)

    # --- The one place that sends a request ---------------------------------------------------

    async def _call(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        params: dict[str, str] | None = None,
        signed: bool = False,
    ) -> httpx.Response:
        headers: dict[str, str] = {}
        if self._actor is not None:
            headers[ACTOR_HEADER] = self._actor
        if body is not None:
            headers["Content-Type"] = "application/json"
        if signed:
            # The signature is of the exact bytes that are sent, as the host makes it (§8).
            headers[SIGNATURE_HEADER] = sign(self._webhook_secret, body or b"", self._now())
        try:
            response = await self._http.request(
                method, path, content=body, params=params, headers=headers
            )
        except httpx.HTTPError as exc:
            # The message of the exception is not logged or shown: only its type.
            log.warning(
                "api call failed",
                extra={"method": method, "path": path, "reason": type(exc).__name__},
            )
            raise ApiError(503, "api_unreachable") from None
        log.info("api call", extra={"method": method, "path": path, "status": response.status_code})
        if response.is_success:
            return response
        try:
            error = ErrorResponse.model_validate(response.json())
        except (ValueError, ValidationError):
            raise ApiError(502, "unexpected_response") from None
        raise ApiError(response.status_code, error.error, error.details)


def _segment(value: Id) -> str:
    """One path segment. A `host_event_ref` can have `:` and `@` (architecture §7)."""
    return quote(str(value), safe="")


def _encode(body: BaseModel) -> bytes:
    return json.dumps(body.model_dump(mode="json", exclude_none=True)).encode("utf-8")


def _parse(model: type[_Model], response: httpx.Response) -> _Model:
    try:
        return model.model_validate(response.json())
    except (ValueError, ValidationError):
        raise ApiError(502, "unexpected_response") from None
