"""The audit trail query (architecture §7; FR-14)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import AwareDatetime

from promotor.api.deps import PrincipalDep, SessionDep
from promotor.audit import service
from promotor.schemas import AuditEntry, AuditListResponse
from promotor.schemas.enums import ActorType

router = APIRouter(tags=["audit"])


@router.get("/audit", response_model=AuditListResponse)
async def query_audit(
    session: SessionDep,
    principal: PrincipalDep,
    campaign_id: uuid.UUID | None = None,
    item_id: uuid.UUID | None = None,
    action: Annotated[str | None, Query(max_length=100, pattern=r"^[A-Za-z0-9_.:-]+$")] = None,
    actor_type: ActorType | None = None,
    since: AwareDatetime | None = None,
    until: AwareDatetime | None = None,
    limit: Annotated[int, Query(ge=1, le=service.MAX_LIMIT)] = service.DEFAULT_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AuditListResponse:
    """The organisation's audit records, newest first."""
    entries = await service.query(
        session,
        principal.organisation_id,
        campaign_id=campaign_id,
        item_id=item_id,
        action=action,
        actor_type=actor_type,
        since=since,
        until=until,
        limit=limit,
        offset=offset,
    )
    return AuditListResponse(entries=[AuditEntry.model_validate(entry) for entry in entries])
