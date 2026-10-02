"""Connection routes (architecture §7, §13; FR-7).

Owner: Phase A.4 (the OAuth routes: Phase A.5, and Phase A.6 for Instagram).
"""

from typing import Annotated

from fastapi import APIRouter, Query, Response, status

from promotor.api.deps import PrincipalDep, RuntimeDep, SessionDep
from promotor.connections import oauth, service
from promotor.schemas import (
    ConnectionListResponse,
    ConnectionResponse,
    EmailConnectionRequest,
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
    channel: OAuthChannel, rt: RuntimeDep, session: SessionDep, principal: PrincipalDep
) -> OAuthStartResponse:
    """Begin the platform's OAuth flow; send the user to the returned URL."""
    authorization_url, state = await oauth.start(
        rt, session, principal.organisation_id, channel, principal.actor
    )
    return OAuthStartResponse(authorization_url=authorization_url, expires_at=state.expires_at)


@router.get("/connections/{channel}/oauth/callback", response_model=ConnectionResponse)
async def oauth_callback(
    channel: OAuthChannel,
    rt: RuntimeDep,
    session: SessionDep,
    state: Annotated[str, Query(min_length=1, max_length=500)],
    code: Annotated[str, Query(min_length=1, max_length=2000)],
) -> ConnectionResponse:
    """The platform's redirect. It carries no API key: the organisation comes from `state`."""
    connection = await oauth.complete(rt, session, channel, state=state, code=code)
    return ConnectionResponse.model_validate(connection)
