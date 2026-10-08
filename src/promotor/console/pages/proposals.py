"""Proposal pages (architecture §20.3): list, accept, reject. Owner: Phase B.1c.

The accept form carries the `proposed_content_hash` that the page showed, and the console sends
that value as `content_hash`. It never reads the proposal again to fill it in: that would accept
content that the tester did not see (D2, EV-12). The api refuses a stale or changed proposal with
a `409`, and the page shows its code and details (EV-13).
"""

import uuid

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

from promotor.console import urls
from promotor.console.client import ApiError
from promotor.console.pages import api, redirect, render
from promotor.schemas import ProposalAcceptRequest, ProposalRejectRequest
from promotor.schemas.enums import ProposalStatus

router = APIRouter()

# The field of the accept form that holds the hash as the page showed it.
HASH_FIELD = "proposed_content_hash"
_SHOWN_STATUSES = (400, 404, 409)


def _page_status(error: ApiError) -> int:
    return error.status if error.status in _SHOWN_STATUSES else 502


async def _page(
    request: Request, campaign_id: uuid.UUID, *, error: ApiError | None = None
) -> Response:
    proposals = (await api(request).list_proposals(campaign_id)).proposals
    return render(
        request,
        "proposals/list.html",
        status_code=_page_status(error) if error else 200,
        campaign_id=campaign_id,
        proposals=proposals,
        # The page has the suggestions, so the navigation can show how many are open.
        suggestion_count=sum(1 for proposal in proposals if proposal.status == ProposalStatus.OPEN),
        error=error,
    )


@router.get(urls.PROPOSALS, response_class=HTMLResponse)
async def proposal_list(request: Request, campaign_id: uuid.UUID) -> Response:
    return await _page(request, campaign_id)


@router.post(urls.PROPOSAL_ACCEPT, response_class=HTMLResponse)
async def accept_proposal(
    request: Request, campaign_id: uuid.UUID, proposal_id: uuid.UUID
) -> Response:
    form = await request.form()
    shown = form.get(HASH_FIELD)
    # A reschedule or a pause has no content, so its form has no hash and the body is empty.
    body = ProposalAcceptRequest(content_hash=shown if isinstance(shown, str) and shown else None)
    try:
        await api(request).accept_proposal(proposal_id, body)
    except ApiError as error:
        return await _page(request, campaign_id, error=error)
    return redirect(urls.proposals(campaign_id), message="The suggestion is accepted.")


@router.post(urls.PROPOSAL_REJECT, response_class=HTMLResponse)
async def reject_proposal(
    request: Request, campaign_id: uuid.UUID, proposal_id: uuid.UUID
) -> Response:
    form = await request.form()
    reason = form.get("reason")
    text = reason.strip() if isinstance(reason, str) else ""
    try:
        await api(request).reject_proposal(proposal_id, ProposalRejectRequest(reason=text or None))
    except ApiError as error:
        return await _page(request, campaign_id, error=error)
    return redirect(urls.proposals(campaign_id), message="The suggestion is rejected.")
