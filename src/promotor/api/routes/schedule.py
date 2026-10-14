"""Schedule, pause and kill-switch routes (architecture §7; FR-4, FR-12). Owner: Phase A.2."""

import uuid

from fastapi import APIRouter

from promotor.api.deps import PrincipalDep, RuntimeDep, SessionDep
from promotor.campaigns import service as campaigns
from promotor.scheduler import service
from promotor.schemas import CancelPendingResponse, ItemResponse, ResumeRequest, ScheduleRequest
from promotor.schemas.common import HostEventRef

router = APIRouter(tags=["schedule"])


@router.put("/items/{item_id}/schedule", response_model=ItemResponse)
async def set_schedule(
    item_id: uuid.UUID,
    body: ScheduleRequest,
    rt: RuntimeDep,
    session: SessionDep,
    principal: PrincipalDep,
) -> ItemResponse:
    """Set or override an item's slot, or publish it now."""
    item = await service.set_slot(
        rt,
        session,
        principal.organisation_id,
        item_id,
        scheduled_at=body.scheduled_at,
        publish_now=body.publish_now,
        actor=principal.actor,
    )
    return await campaigns.item_response(session, item, rt.clock.now())


@router.post("/items/{item_id}/pause", response_model=ItemResponse)
async def pause_item(
    item_id: uuid.UUID, rt: RuntimeDep, session: SessionDep, principal: PrincipalDep
) -> ItemResponse:
    item = await service.pause_item(
        rt, session, principal.organisation_id, item_id, principal.actor
    )
    return await campaigns.item_response(session, item, rt.clock.now())


@router.post("/items/{item_id}/resume", response_model=ItemResponse)
async def resume_item(
    item_id: uuid.UUID,
    rt: RuntimeDep,
    session: SessionDep,
    principal: PrincipalDep,
    body: ResumeRequest | None = None,
) -> ItemResponse:
    """Release a paused item. One whose slot has passed is a `409 slot_passed` unless
    `publish_now` is set."""
    item = await service.resume_item(
        rt,
        session,
        principal.organisation_id,
        item_id,
        principal.actor,
        publish_now=body is not None and body.publish_now,
    )
    return await campaigns.item_response(session, item, rt.clock.now())


@router.post("/items/{item_id}/cancel", response_model=ItemResponse)
async def cancel_item(
    item_id: uuid.UUID, rt: RuntimeDep, session: SessionDep, principal: PrincipalDep
) -> ItemResponse:
    item = await service.cancel_item(
        rt, session, principal.organisation_id, item_id, principal.actor
    )
    return await campaigns.item_response(session, item, rt.clock.now())


@router.post("/events/{host_event_ref}/cancel-pending", response_model=CancelPendingResponse)
async def cancel_pending_for_event(
    host_event_ref: HostEventRef, rt: RuntimeDep, session: SessionDep, principal: PrincipalDep
) -> CancelPendingResponse:
    """Kill switch: cancel every pending item of one event."""
    items = await service.cancel_pending_for_event(
        rt, session, principal.organisation_id, host_event_ref, principal.actor
    )
    return CancelPendingResponse(
        campaign_ids=sorted({item.campaign_id for item in items}),
        cancelled_item_ids=[item.id for item in items],
    )


@router.post("/organisation/cancel-pending", response_model=CancelPendingResponse)
async def cancel_pending_for_organisation(
    rt: RuntimeDep, session: SessionDep, principal: PrincipalDep
) -> CancelPendingResponse:
    """Kill switch: cancel every pending item of the organisation."""
    items = await service.cancel_pending_for_organisation(
        rt, session, principal.organisation_id, principal.actor
    )
    return CancelPendingResponse(
        campaign_ids=sorted({item.campaign_id for item in items}),
        cancelled_item_ids=[item.id for item in items],
    )
