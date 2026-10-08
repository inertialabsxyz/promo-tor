"""Host stand-in forms (architecture §20.4): event change and sales snapshot. Owner: Phase B.1c.

For the time before the ticket system is connected. `ApiClient` signs the exact bytes of each body
with the inbound webhook secret, so the api cannot tell these forms from the host. These forms
are removed when the ticket system sends the notifications.
"""

import uuid
from typing import Any

from fastapi import APIRouter, Request
from fastapi.datastructures import FormData
from fastapi.responses import HTMLResponse, Response
from pydantic import ValidationError

from promotor.console import urls
from promotor.console.client import ApiError
from promotor.console.pages import api, now, redirect, render
from promotor.schemas import (
    CampaignResponse,
    EventChangeRequest,
    EventIn,
    SalesSnapshotRequest,
)
from promotor.schemas.enums import EventChangeType

router = APIRouter()

# The event fields that the `updated` form shows, in the order of the form. `host_event_ref` is
# not one of them: it is the campaign's, and it cannot change (architecture §8.1).
EVENT_FIELDS = (
    "title", "description", "imageUrl", "category", "eventDate", "venue", "price", "ticketUrl",
)  # fmt: skip
_SHOWN_STATUSES = (400, 404, 409)


def _page_status(error: ApiError) -> int:
    return error.status if error.status in _SHOWN_STATUSES else 502


def _text(form: FormData, name: str) -> str:
    value = form.get(name)
    return value.strip() if isinstance(value, str) else ""


def _delivery_id() -> str:
    """A new `delivery_id` for each submission (architecture §20.4)."""
    return f"console-{uuid.uuid4().hex}"


def _validation_error(exc: ValidationError) -> ApiError:
    """The location and the message of each error, as the api shows them. Never the value that
    was typed."""
    details = [
        {"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]}
        for error in exc.errors(include_url=False, include_input=False, include_context=False)
    ]
    return ApiError(400, "validation_error", details)


async def _page(
    request: Request,
    campaign_id: uuid.UUID,
    *,
    error: ApiError | None = None,
    event: dict[str, str] | None = None,
    sales: dict[str, str] | None = None,
) -> Response:
    """The two forms. `event` and `sales` are the values to put back after an error; otherwise
    the event form shows the campaign's current event."""
    campaign = await api(request).get_campaign(campaign_id)
    current = {name: str(campaign.event.get(name) or "") for name in EVENT_FIELDS}
    return render(
        request,
        "standin/page.html",
        status_code=_page_status(error) if error else 200,
        campaign_id=campaign_id,
        campaign=campaign,
        event=event or current,
        sales=sales or {},
        change_types=[change.value for change in EventChangeType],
        error=error,
    )


@router.get(urls.STANDIN, response_class=HTMLResponse)
async def standin_page(request: Request, campaign_id: uuid.UUID) -> Response:
    return await _page(request, campaign_id)


@router.post(urls.STANDIN_EVENT_CHANGE, response_class=HTMLResponse)
async def send_event_change(request: Request, campaign_id: uuid.UUID) -> Response:
    form = await request.form()
    campaign: CampaignResponse = await api(request).get_campaign(campaign_id)
    typed = {name: _text(form, name) for name in EVENT_FIELDS}
    try:
        change_type = EventChangeType(_text(form, "type"))
        event: EventIn | None = None
        if change_type == EventChangeType.UPDATED:
            # The complete event, with the campaign's own `host_event_ref` (architecture §8.1).
            # A blank optional field is left out.
            values: dict[str, Any] = {
                name: value
                for name, value in typed.items()
                if value or name in ("title", "description")
            }
            event = EventIn.model_validate({"host_event_ref": campaign.host_event_ref, **values})
        body = EventChangeRequest(delivery_id=_delivery_id(), type=change_type, event=event)
    except ValueError as exc:
        error = _validation_error(exc) if isinstance(exc, ValidationError) else None
        return await _page(
            request,
            campaign_id,
            error=error or ApiError(400, "validation_error", "the change type is not known"),
            event=typed,
        )
    try:
        sent = await api(request).send_event_change(campaign.host_event_ref, body)
    except ApiError as error:
        return await _page(request, campaign_id, error=error, event=typed)
    return redirect(
        urls.standin(campaign_id),
        message=(
            f"Event change {change_type.value}: {sent.status}. "
            f"The event is {sent.event_status.value}, facts version {sent.facts_version}."
        ),
    )


@router.post(urls.STANDIN_SALES, response_class=HTMLResponse)
async def send_sales(request: Request, campaign_id: uuid.UUID) -> Response:
    form = await request.form()
    campaign = await api(request).get_campaign(campaign_id)
    typed = {name: _text(form, name) for name in ("tickets_sold", "capacity")}
    try:
        # The console sets `as_of` to the current time of its one time source.
        body = SalesSnapshotRequest.model_validate({**typed, "as_of": now(request)})
    except ValidationError as exc:
        return await _page(request, campaign_id, error=_validation_error(exc), sales=typed)
    try:
        sent = await api(request).send_sales(campaign.host_event_ref, body)
    except ApiError as error:
        return await _page(request, campaign_id, error=error, sales=typed)
    return redirect(
        urls.standin(campaign_id),
        message=f"Sales snapshot sent: {sent.tickets_sold} of {sent.capacity} tickets sold.",
    )
