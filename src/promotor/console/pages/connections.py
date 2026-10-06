"""Connection pages (architecture §20.3): status, connect, disconnect. Owner: Phase B.1c.

A stub: each route is registered with its path from `urls.py` and answers `501`. Phase B.1c
replaces the body of this module.
"""

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, Response

from promotor.console import urls
from promotor.schemas.enums import ConnectionChannel, OAuthChannel

router = APIRouter()


@router.get(urls.CONNECTIONS, response_class=HTMLResponse)
async def connection_list() -> Response:
    # Phase B.1c stub — owner implements
    raise HTTPException(status_code=501)


@router.post(urls.CONNECTION_EMAIL, response_class=HTMLResponse)
async def connect_email() -> Response:
    # Phase B.1c stub — owner implements
    raise HTTPException(status_code=501)


@router.post(urls.CONNECTION_OAUTH_START, response_class=HTMLResponse)
async def start_oauth(channel: OAuthChannel) -> Response:
    # Phase B.1c stub — owner implements
    raise HTTPException(status_code=501)


@router.post(urls.CONNECTION_DISCONNECT, response_class=HTMLResponse)
async def disconnect(channel: ConnectionChannel) -> Response:
    # Phase B.1c stub — owner implements
    raise HTTPException(status_code=501)
