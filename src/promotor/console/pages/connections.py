"""Connection pages (architecture §20.3): status, connect, disconnect. Owner: Phase B.1c.

The Resend key goes from the form to the api and nowhere else: it is in no page, no redirect
address and no log line (EV-9). After the consent of X or Instagram, the api sends the browser
back to this page with `channel` and `result` in the address (architecture §13, §19 item 59), and
the page shows the result in words for people.
"""

from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import SecretStr

from promotor.console import display, urls
from promotor.console.client import ApiError
from promotor.console.pages import api, redirect, render
from promotor.schemas import ConnectionResponse, EmailConnectionRequest, OAuthStartRequest
from promotor.schemas.enums import ConnectionChannel, OAuthChannel

router = APIRouter()

# The statuses of the api that the page shows as they are; the others are shown as `502`, as the
# app's error handler does (a `401` is the console's key, not the tester).
_SHOWN_STATUSES = (400, 404, 409)


def _page_status(error: ApiError) -> int:
    return error.status if error.status in _SHOWN_STATUSES else 502


async def _page(
    request: Request,
    *,
    error: ApiError | None = None,
    from_address: str = "",
    message: str | None = None,
) -> Response:
    """The connections page. `from_address` is put back in the form after an error; the key
    never is: the template has no value for it."""
    connections = (await api(request).list_connections()).connections
    by_channel: dict[str, ConnectionResponse] = {
        connection.channel.value: connection for connection in connections
    }
    # The result of a connection, after the api sent the browser back here (§20.3).
    result = display.connection_result(
        request.query_params.get("channel"), request.query_params.get("result")
    )
    context: dict[str, Any] = {
        "channels": [channel.value for channel in ConnectionChannel],
        "connections": by_channel,
        "from_address": from_address,
        "error": error,
        "result": result,
        "result_connection": by_channel.get(result.channel) if result else None,
    }
    if message:
        context["message"] = message
    return render(
        request,
        "connections/list.html",
        status_code=_page_status(error) if error else 200,
        **context,
    )


@router.get(urls.CONNECTIONS, response_class=HTMLResponse)
async def connection_list(request: Request) -> Response:
    return await _page(request)


@router.post(urls.CONNECTION_EMAIL, response_class=HTMLResponse)
async def connect_email(request: Request) -> Response:
    form = await request.form()
    key, address = form.get("api_key"), form.get("from_address")
    body = EmailConnectionRequest(
        api_key=SecretStr(key if isinstance(key, str) else ""),
        from_address=address.strip() if isinstance(address, str) else "",
    )
    try:
        await api(request).connect_email(body)
    except ApiError as error:
        return await _page(request, error=error, from_address=body.from_address)
    return redirect(urls.CONNECTIONS, message="Email is connected.")


@router.post(urls.CONNECTION_OAUTH_START, response_class=HTMLResponse)
async def start_oauth(request: Request, channel: OAuthChannel) -> Response:
    # After the consent, the api sends the browser back to this page with the result.
    base = request.app.state.public_base_url or str(request.base_url).rstrip("/")
    body = OAuthStartRequest(return_url=base + urls.CONNECTIONS)
    try:
        started = await api(request).oauth_start(channel, body)
    except ApiError as error:
        return await _page(request, error=error)
    # The api's answer is not trusted blindly: the browser goes to a web address only.
    if urlsplit(started.authorization_url).scheme not in ("https", "http"):
        return await _page(request, error=ApiError(502, "unexpected_response"))
    # Not `redirect()`: the address is the platform's, not a console page.
    return Response(status_code=303, headers={"Location": started.authorization_url})


@router.post(urls.CONNECTION_DISCONNECT, response_class=HTMLResponse)
async def disconnect(request: Request, channel: ConnectionChannel) -> Response:
    try:
        await api(request).disconnect(channel)
    except ApiError as error:
        return await _page(request, error=error)
    return redirect(urls.CONNECTIONS, message=f"{display.channel_words(channel)} is disconnected.")
