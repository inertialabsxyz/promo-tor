"""The signed sales-pace webhook (architecture §7, §14.1; FR-15). Owner: Phase A.7."""

from fastapi import APIRouter

from promotor.api.deps import RuntimeDep, SessionDep, SignedHostDep
from promotor.metrics import service
from promotor.schemas import SalesSnapshotRequest, SalesSnapshotResponse
from promotor.schemas.common import HostEventRef

router = APIRouter(tags=["sales"])


@router.post("/events/{host_event_ref}/sales", response_model=SalesSnapshotResponse)
async def record_sales(
    host_event_ref: HostEventRef,
    body: SalesSnapshotRequest,
    rt: RuntimeDep,
    session: SessionDep,
    organisation_id: SignedHostDep,
) -> SalesSnapshotResponse:
    """The host reports aggregate ticket sales for an event."""
    snapshot = await service.record_sales(
        rt,
        session,
        organisation_id,
        host_event_ref,
        tickets_sold=body.tickets_sold,
        capacity=body.capacity,
        as_of=body.as_of,
    )
    return SalesSnapshotResponse.model_validate(snapshot)
