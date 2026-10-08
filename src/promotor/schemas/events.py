"""The event object and the inbound event-change webhook (architecture §7, §8.1). Frozen."""

from typing import Annotated, Any, Self

from pydantic import StringConstraints, model_validator

from promotor.schemas.common import (
    AwareDatetimeField,
    HostEventRef,
    RequestModel,
    ResponseModel,
    ShortText,
    WebUrl,
)
from promotor.schemas.enums import EventChangeType, EventStatus

# The bounds are promo-kit's input bounds, so a valid event here is a valid event there.
_Title = Annotated[str, StringConstraints(min_length=1, max_length=300)]
_Description = Annotated[str, StringConstraints(min_length=1, max_length=5000)]
_DeliveryId = Annotated[str, StringConstraints(min_length=1, max_length=200)]


class EventIn(RequestModel):
    """promo-kit's event fields plus the host's reference and the ticket address. The names are
    promo-kit's."""

    host_event_ref: HostEventRef
    title: _Title
    description: _Description
    imageUrl: ShortText | None = None
    category: ShortText | None = None
    # Must carry a UTC offset; a naive date-time is a 400.
    eventDate: AwareDatetimeField | None = None
    venue: ShortText | None = None
    price: ShortText | None = None
    # Where a visitor buys a ticket: the landing page links to it (architecture §12).
    ticketUrl: WebUrl | None = None

    def payload(self) -> dict[str, Any]:
        """The JSON form stored in `events.payload` and sent to promo-kit."""
        return self.model_dump(mode="json", exclude={"host_event_ref"})


class EventChangeRequest(RequestModel):
    """Body of the signed `POST /events/{host_event_ref}/changes` webhook."""

    delivery_id: _DeliveryId
    type: EventChangeType
    event: EventIn | None = None

    @model_validator(mode="after")
    def _event_only_with_updated(self) -> Self:
        if self.type == EventChangeType.UPDATED and self.event is None:
            raise ValueError("an 'updated' change must carry the new event")
        if self.type != EventChangeType.UPDATED and self.event is not None:
            raise ValueError("only an 'updated' change carries an event")
        return self


class EventChangeResponse(ResponseModel):
    # "accepted" or, for a repeated delivery_id, "duplicate".
    status: str
    host_event_ref: str
    event_status: EventStatus
    facts_version: int
