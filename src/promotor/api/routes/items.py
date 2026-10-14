"""Item routes: read, versions, edit, approve (architecture §7; FR-2, FR-3)."""

import uuid

from fastapi import APIRouter

from promotor.api.deps import PrincipalDep, RuntimeDep, SessionDep, StaffActorDep
from promotor.approvals import service as approvals
from promotor.campaigns import service
from promotor.schemas import (
    ApproveRequest,
    EditContentRequest,
    ItemResponse,
    VersionListResponse,
    VersionResponse,
)

router = APIRouter(tags=["items"])


@router.get("/items/{item_id}", response_model=ItemResponse)
async def get_item(
    item_id: uuid.UUID, rt: RuntimeDep, session: SessionDep, principal: PrincipalDep
) -> ItemResponse:
    item = await service.get_item(session, principal.organisation_id, item_id)
    return await service.item_response(session, item, rt.clock.now())


@router.get("/items/{item_id}/versions", response_model=VersionListResponse)
async def list_versions(
    item_id: uuid.UUID, session: SessionDep, principal: PrincipalDep
) -> VersionListResponse:
    """Every content version of the item, oldest first. Prior versions are retained (FR-2)."""
    item = await service.get_item(session, principal.organisation_id, item_id)
    versions = await service.list_versions(session, item.id)
    return VersionListResponse(
        versions=[VersionResponse.model_validate(version) for version in versions]
    )


@router.put("/items/{item_id}/content", response_model=ItemResponse)
async def edit_content(
    item_id: uuid.UUID,
    body: EditContentRequest,
    rt: RuntimeDep,
    session: SessionDep,
    principal: PrincipalDep,
) -> ItemResponse:
    """Edit an item: a new content version. Voids the item's approval (EV-3)."""
    item = await service.get_item(session, principal.organisation_id, item_id, for_update=True)
    await service.edit_content(rt, session, item, body.content, principal.actor)
    return await service.item_response(session, item, rt.clock.now())


@router.post("/items/{item_id}/approve", response_model=ItemResponse)
async def approve_item(
    item_id: uuid.UUID,
    body: ApproveRequest,
    rt: RuntimeDep,
    session: SessionDep,
    principal: PrincipalDep,
    actor: StaffActorDep,
) -> ItemResponse:
    """Approve the item's current content. `content_hash` and `facts_version` must be the ones
    the approver saw. An item whose slot has passed is a `409 slot_passed` unless `publish_now`
    is set."""
    item = await service.get_item(session, principal.organisation_id, item_id, for_update=True)
    await approvals.approve(
        rt,
        session,
        item,
        content_hash=body.content_hash,
        facts_version=body.facts_version,
        actor=actor,
        publish_now=body.publish_now,
    )
    return await service.item_response(session, item, rt.clock.now())
