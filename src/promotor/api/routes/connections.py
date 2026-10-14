"""Connection routes (architecture §7, §13; FR-7).

Owner: Phase A.4 (the OAuth routes: Phase A.5, and Phase A.6 for Instagram).
"""

from fastapi import APIRouter, Response, status
from fastapi.responses import HTMLResponse

from promotor.api.deps import PrincipalDep, RuntimeDep, SessionDep
from promotor.connections import oauth, result_page, service
from promotor.schemas import (
    ConnectionListResponse,
    ConnectionResponse,
    EmailConnectionRequest,
    OAuthStartRequest,
    OAuthStartResponse,
)
from promotor.schemas.enums import ConnectionChannel, OAuthChannel

router = APIRouter(tags=["connections"])


@router.get("/connections", response_model=ConnectionListResponse)
async def list_connections(
    rt: RuntimeDep, session: SessionDep, principal: PrincipalDep
) -> ConnectionListResponse:
    connections = await service.list_connections(rt, session, principal.organisation_id)
    return ConnectionListResponse(
        connections=[ConnectionResponse.model_validate(connection) for connection in connections]
    )


@router.put("/connections/email", response_model=ConnectionResponse)
async def connect_email(
    body: EmailConnectionRequest, rt: RuntimeDep, session: SessionDep, principal: PrincipalDep
) -> ConnectionResponse:
    """Connect the email provider with an API key and a verified from-address."""
    connection = await service.connect_email(
        rt,
        session,
        principal.organisation_id,
        api_key=body.api_key,
        from_address=body.from_address,
        actor=principal.actor,
    )
    return ConnectionResponse.model_validate(connection)


@router.delete("/connections/{channel}", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect(
    channel: ConnectionChannel, rt: RuntimeDep, session: SessionDep, principal: PrincipalDep
) -> Response:
    await service.disconnect(rt, session, principal.organisation_id, channel, principal.actor)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/connections/{channel}/oauth/start", response_model=OAuthStartResponse)
async def oauth_start(
    channel: OAuthChannel,
    rt: RuntimeDep,
    session: SessionDep,
    principal: PrincipalDep,
    body: OAuthStartRequest | None = None,
) -> OAuthStartResponse:
    """Begin the platform's OAuth flow; send the user to the returned URL. After the consent,
    the browser comes back to `return_url`, if it is given, with the result."""
    authorization_url, state = await oauth.start(
        rt,
        session,
        principal.organisation_id,
        channel,
        principal.actor,
        return_url=body.return_url if body is not None else None,
    )
    return OAuthStartResponse(authorization_url=authorization_url, expires_at=state.expires_at)


@router.get(
    "/connections/{channel}/oauth/callback",
    response_class=HTMLResponse,
    responses={303: {"description": "To the return address, with `channel` and `result`"}},
)
async def oauth_callback(
    channel: OAuthChannel,
    rt: RuntimeDep,
    session: SessionDep,
    state: str | None = None,
    code: str | None = None,
    error: str | None = None,
) -> Response:
    """The platform's redirect. It carries no API key: the organisation comes from `state`.

    A person reads the answer, not a program (architecture §13): a redirect to the host's
    return address with the result, or a short page in plain words. Never JSON."""
    outcome = await oauth.callback(rt, session, channel, state=state, code=code, error=error)
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    if outcome.return_to is not None:
        return Response(status_code=303, headers={**headers, "Location": outcome.return_to})
    return HTMLResponse(
        result_page.render(channel, outcome.result, outcome.account_type),
        status_code=result_page.STATUS[outcome.result],
        headers={**headers, "Content-Security-Policy": result_page.CONTENT_SECURITY_POLICY},
    )
