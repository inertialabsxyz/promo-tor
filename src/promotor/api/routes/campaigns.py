"""Campaign routes (architecture §7; FR-1, FR-2)."""

import uuid

from fastapi import APIRouter, status

from promotor.api.deps import PrincipalDep, RuntimeDep, SessionDep
from promotor.campaigns import service
from promotor.schemas import (
    CampaignCreateRequest,
    CampaignListResponse,
    CampaignResponse,
    RegenerateRequest,
)
from promotor.schemas.common import HostEventRef
from promotor.schemas.enums import AssetName

router = APIRouter(tags=["campaigns"])


@router.post("/campaigns", response_model=CampaignResponse, status_code=status.HTTP_201_CREATED)
async def create_campaign(
    body: CampaignCreateRequest, rt: RuntimeDep, session: SessionDep, principal: PrincipalDep
) -> CampaignResponse:
    """Create a campaign from an event: request a promo kit from promo-kit and store it."""
    campaign = await service.create_campaign(
        rt, session, principal.organisation_id, body, principal.actor
    )
    return await service.campaign_response(session, campaign, rt.clock.now())


@router.get("/campaigns", response_model=CampaignListResponse)
async def list_campaigns(
    session: SessionDep, principal: PrincipalDep, host_event_ref: HostEventRef | None = None
) -> CampaignListResponse:
    rows = await service.list_campaigns(
        session, principal.organisation_id, host_event_ref=host_event_ref
    )
    return CampaignListResponse(
        campaigns=[service.campaign_summary(campaign, event) for campaign, event in rows]
    )


@router.get("/campaigns/{campaign_id}", response_model=CampaignResponse)
async def get_campaign(
    campaign_id: uuid.UUID, rt: RuntimeDep, session: SessionDep, principal: PrincipalDep
) -> CampaignResponse:
    campaign = await service.get_campaign(session, principal.organisation_id, campaign_id)
    return await service.campaign_response(session, campaign, rt.clock.now())


@router.post("/campaigns/{campaign_id}/assets/{asset}/regenerate", response_model=CampaignResponse)
async def regenerate_asset(
    campaign_id: uuid.UUID,
    asset: AssetName,
    rt: RuntimeDep,
    session: SessionDep,
    principal: PrincipalDep,
    body: RegenerateRequest | None = None,
) -> CampaignResponse:
    """Regenerate one asset through promo-kit, optionally steered by a hint."""
    body = body or RegenerateRequest()
    campaign = await service.get_campaign(
        session, principal.organisation_id, campaign_id, for_update=True
    )
    await service.regenerate(
        rt,
        session,
        campaign,
        asset,
        tweak_hint=body.tweak_hint,
        item_ids=body.item_ids,
        actor=principal.actor,
    )
    return await service.campaign_response(session, campaign, rt.clock.now())
