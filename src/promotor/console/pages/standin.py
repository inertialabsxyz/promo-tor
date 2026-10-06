"""Host stand-in forms (architecture §20.4): event change and sales snapshot. Owner: Phase B.1c.

A stub: each route is registered with its path from `urls.py` and answers `501`. Phase B.1c
replaces the body of this module.
"""

import uuid

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, Response

from promotor.console import urls

router = APIRouter()


@router.get(urls.STANDIN, response_class=HTMLResponse)
async def standin_page(campaign_id: uuid.UUID) -> Response:
    # Phase B.1c stub — owner implements
    raise HTTPException(status_code=501)


@router.post(urls.STANDIN_EVENT_CHANGE, response_class=HTMLResponse)
async def send_event_change(campaign_id: uuid.UUID) -> Response:
    # Phase B.1c stub — owner implements
    raise HTTPException(status_code=501)


@router.post(urls.STANDIN_SALES, response_class=HTMLResponse)
async def send_sales(campaign_id: uuid.UUID) -> Response:
    # Phase B.1c stub — owner implements
    raise HTTPException(status_code=501)
