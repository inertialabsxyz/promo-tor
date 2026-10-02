"""The signed event-change webhook (architecture §7, §8.1; FR-6)."""

from fastapi import APIRouter

from promotor.api.deps import RuntimeDep, SessionDep, SignedHostDep
from promotor.auth import HOST_ACTOR
from promotor.events import service
from promotor.schemas import EventChangeRequest, EventChangeResponse
from promotor.schemas.common import HostEventRef

router = APIRouter(tags=["events"])


@router.post("/events/{host_event_ref}/changes", response_model=EventChangeResponse)
async def event_changed(
    host_event_ref: HostEventRef,
    body: EventChangeRequest,
    rt: RuntimeDep,
    session: SessionDep,
    organisation_id: SignedHostDep,
) -> EventChangeResponse:
    """The host reports that an event was updated, cancelled or sold out."""
    result = await service.apply_change(
        rt, session, organisation_id, host_event_ref, body, HOST_ACTOR
    )
    return EventChangeResponse(
        status="duplicate" if result.duplicate else "accepted",
        host_event_ref=result.event.host_event_ref,
        event_status=result.event.status,
        facts_version=result.event.facts_version,
    )
