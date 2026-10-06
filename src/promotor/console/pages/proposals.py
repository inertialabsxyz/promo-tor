"""Proposal pages (architecture §20.3): list, accept, reject. Owner: Phase B.1c.

A stub: each route is registered with its path from `urls.py` and answers `501`. Phase B.1c
replaces the body of this module.
"""

import uuid

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, Response

from promotor.console import urls

router = APIRouter()


@router.get(urls.PROPOSALS, response_class=HTMLResponse)
async def proposal_list(campaign_id: uuid.UUID) -> Response:
    # Phase B.1c stub — owner implements
    raise HTTPException(status_code=501)


@router.post(urls.PROPOSAL_ACCEPT, response_class=HTMLResponse)
async def accept_proposal(campaign_id: uuid.UUID, proposal_id: uuid.UUID) -> Response:
    # Phase B.1c stub — owner implements
    raise HTTPException(status_code=501)


@router.post(urls.PROPOSAL_REJECT, response_class=HTMLResponse)
async def reject_proposal(campaign_id: uuid.UUID, proposal_id: uuid.UUID) -> Response:
    # Phase B.1c stub — owner implements
    raise HTTPException(status_code=501)
