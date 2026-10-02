"""Proposal routes (architecture §7, §14.4; FR-17, FR-18). Owner: Phase A.7."""

import uuid

from fastapi import APIRouter

from promotor.api.deps import PrincipalDep, RuntimeDep, SessionDep, StaffActorDep
from promotor.proposals import service
from promotor.schemas import (
    ProposalAcceptRequest,
    ProposalListResponse,
    ProposalRejectRequest,
    ProposalResponse,
)
from promotor.schemas.enums import ProposalStatus

router = APIRouter(tags=["proposals"])


@router.get("/campaigns/{campaign_id}/proposals", response_model=ProposalListResponse)
async def list_proposals(
    campaign_id: uuid.UUID,
    rt: RuntimeDep,
    session: SessionDep,
    principal: PrincipalDep,
    status: ProposalStatus | None = None,
) -> ProposalListResponse:
    proposals = await service.list_for_campaign(
        rt, session, principal.organisation_id, campaign_id, status=status
    )
    return ProposalListResponse(
        proposals=[ProposalResponse.model_validate(proposal) for proposal in proposals]
    )


@router.get("/proposals/{proposal_id}", response_model=ProposalResponse)
async def get_proposal(
    proposal_id: uuid.UUID, rt: RuntimeDep, session: SessionDep, principal: PrincipalDep
) -> ProposalResponse:
    proposal = await service.get(rt, session, principal.organisation_id, proposal_id)
    return ProposalResponse.model_validate(proposal)


@router.post("/proposals/{proposal_id}/accept", response_model=ProposalResponse)
async def accept_proposal(
    proposal_id: uuid.UUID,
    rt: RuntimeDep,
    session: SessionDep,
    principal: PrincipalDep,
    actor: StaffActorDep,
    body: ProposalAcceptRequest | None = None,
) -> ProposalResponse:
    """Accept a proposal as the acting user. Accepting content is the approval of that content."""
    body = body or ProposalAcceptRequest()
    proposal = await service.accept(
        rt,
        session,
        principal.organisation_id,
        proposal_id,
        content_hash=body.content_hash,
        content=body.content,
        actor=actor,
    )
    return ProposalResponse.model_validate(proposal)


@router.post("/proposals/{proposal_id}/reject", response_model=ProposalResponse)
async def reject_proposal(
    proposal_id: uuid.UUID,
    rt: RuntimeDep,
    session: SessionDep,
    principal: PrincipalDep,
    actor: StaffActorDep,
    body: ProposalRejectRequest | None = None,
) -> ProposalResponse:
    body = body or ProposalRejectRequest()
    proposal = await service.reject(
        rt, session, principal.organisation_id, proposal_id, reason=body.reason, actor=actor
    )
    return ProposalResponse.model_validate(proposal)
