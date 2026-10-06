"""Campaign pages (architecture §20.3): campaigns, items and the poster. Owner: Phase B.1b.

A stub: each route is registered with its path from `urls.py` and answers `501`. Phase B.1b
replaces the body of this module.
"""

import uuid

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, Response

from promotor.console import urls
from promotor.schemas.enums import AssetName

router = APIRouter()


@router.get(urls.CAMPAIGNS, response_class=HTMLResponse)
async def campaign_list() -> Response:
    # Phase B.1b stub — owner implements
    raise HTTPException(status_code=501)


# Registered before `CAMPAIGN`, which has the same shape.
@router.get(urls.CAMPAIGN_NEW, response_class=HTMLResponse)
async def new_campaign_form() -> Response:
    # Phase B.1b stub — owner implements
    raise HTTPException(status_code=501)


@router.post(urls.CAMPAIGNS, response_class=HTMLResponse)
async def create_campaign() -> Response:
    # Phase B.1b stub — owner implements
    raise HTTPException(status_code=501)


@router.get(urls.CAMPAIGN, response_class=HTMLResponse)
async def campaign_page(campaign_id: uuid.UUID) -> Response:
    # Phase B.1b stub — owner implements
    raise HTTPException(status_code=501)


@router.post(urls.ASSET_REGENERATE, response_class=HTMLResponse)
async def regenerate_asset(campaign_id: uuid.UUID, asset: AssetName) -> Response:
    # Phase B.1b stub — owner implements
    raise HTTPException(status_code=501)


@router.post(urls.KILL_SWITCH, response_class=HTMLResponse)
async def kill_switch(campaign_id: uuid.UUID) -> Response:
    # Phase B.1b stub — owner implements
    raise HTTPException(status_code=501)


@router.get(urls.ITEM, response_class=HTMLResponse)
async def item_page(campaign_id: uuid.UUID, item_id: uuid.UUID) -> Response:
    # Phase B.1b stub — owner implements
    raise HTTPException(status_code=501)


@router.post(urls.ITEM_CONTENT, response_class=HTMLResponse)
async def edit_item(campaign_id: uuid.UUID, item_id: uuid.UUID) -> Response:
    # Phase B.1b stub — owner implements
    raise HTTPException(status_code=501)


@router.post(urls.ITEM_APPROVE, response_class=HTMLResponse)
async def approve_item(campaign_id: uuid.UUID, item_id: uuid.UUID) -> Response:
    # Phase B.1b stub — owner implements
    raise HTTPException(status_code=501)


@router.post(urls.ITEM_SCHEDULE, response_class=HTMLResponse)
async def set_slot(campaign_id: uuid.UUID, item_id: uuid.UUID) -> Response:
    # Phase B.1b stub — owner implements
    raise HTTPException(status_code=501)


@router.post(urls.ITEM_PUBLISH_NOW, response_class=HTMLResponse)
async def publish_now(campaign_id: uuid.UUID, item_id: uuid.UUID) -> Response:
    # Phase B.1b stub — owner implements
    raise HTTPException(status_code=501)


@router.post(urls.ITEM_PAUSE, response_class=HTMLResponse)
async def pause_item(campaign_id: uuid.UUID, item_id: uuid.UUID) -> Response:
    # Phase B.1b stub — owner implements
    raise HTTPException(status_code=501)


@router.post(urls.ITEM_RESUME, response_class=HTMLResponse)
async def resume_item(campaign_id: uuid.UUID, item_id: uuid.UUID) -> Response:
    # Phase B.1b stub — owner implements
    raise HTTPException(status_code=501)


@router.post(urls.ITEM_CANCEL, response_class=HTMLResponse)
async def cancel_item(campaign_id: uuid.UUID, item_id: uuid.UUID) -> Response:
    # Phase B.1b stub — owner implements
    raise HTTPException(status_code=501)


@router.get(urls.POSTER, response_class=Response)
async def poster(sha256: str) -> Response:
    # Phase B.1b stub — owner implements
    raise HTTPException(status_code=501)
