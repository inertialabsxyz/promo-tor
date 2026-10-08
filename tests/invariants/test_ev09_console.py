"""EV-9 — Secrets stay secret, in the console.

The console's API key, webhook secret, access codes and session key never appear in its pages,
its responses or its logs — also when the api answers with an error (requirements NFR-3, NFR-9;
architecture §20.5, §20.6).

The page check is a loop over every `GET` route that the app registers, with the IDs of a real
campaign, so it reads the pages of each page module with no change to this file.
"""

import io
import json
import logging
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import Response
from pydantic import SecretStr
from tests.console.conftest import *  # noqa: F403  (the console fixtures)
from tests.console.conftest import (
    OTHER_TESTER,
    OTHER_TESTER_CODE,
    SESSION_SECRET,
    TESTER,
    TESTER_CODE,
    ApiCalls,
    BuildConsole,
    console_path,
    console_routes,
)
from tests.helpers import Org

from promotor.console import pages, urls
from promotor.console.auth import FORM_TOKEN_FIELD, SESSION_COOKIE, build_auth
from promotor.console.client import ApiClient, ApiError
from promotor.console.pages.campaigns import ALL_TAB, CHANNEL_TABS, EVENT_TAB, tab_path
from promotor.console.settings import ConsoleSettings

# Each tab of the campaign page: the items of one channel, all items and the event details.
TABS = (ALL_TAB, *(key for key, _ in CHANNEL_TABS), EVENT_TAB)

# A key that the api does not know: each call of a console that has it is refused with a `401`.
WRONG_API_KEY = "ptk_wrong-key-0123456789abcdefghijklmnopqrstuvwxyz"


@pytest.fixture
def secrets(org: Org) -> dict[str, str]:
    """Each configured secret of the console (architecture §15)."""
    return {
        "the API key": org.api_key,
        "the inbound webhook secret": org.inbound_secret,
        "the session key": SESSION_SECRET,
        "an access code": TESTER_CODE,
        "another tester's access code": OTHER_TESTER_CODE,
    }


class Recorder:
    """Collects every response of the console: the status line, the headers and the body."""

    def __init__(self) -> None:
        self.responses: list[httpx.Response] = []

    def add(self, response: httpx.Response) -> httpx.Response:
        self.responses.append(response)
        return response

    def text(self) -> str:
        parts: list[str] = []
        for response in self.responses:
            parts.append(f"{response.status_code} {response.reason_phrase}")
            # Every header, the `Set-Cookie` values included.
            parts.extend(f"{name}: {value}" for name, value in response.headers.multi_items())
            parts.append(response.text)
        return "\n".join(parts)


def _assert_absent(secrets: dict[str, str], text: str, where: str) -> None:
    for name, value in secrets.items():
        assert value not in text, f"{name} is in {where}"


def _add_api_page(app: FastAPI) -> None:
    """A page that reads the api, so that the checks have an api call before B.1b and B.1c
    write the real pages."""

    @app.get("/test/api")
    async def api_page(request: Request) -> Response:
        campaigns = await pages.api(request).list_campaigns()
        return pages.render(request, "error.html", title=f"{len(campaigns.campaigns)}", text=None)


async def _use_every_route(
    app: FastAPI,
    client: httpx.AsyncClient,
    token: str,
    campaign: dict[str, Any],
    recorder: Recorder,
) -> None:
    """Read every page and send every action of the app, as a signed-in tester."""
    for route in console_routes(app):
        if route.path in (urls.LOGIN, urls.LOGOUT):
            continue
        path = console_path(route.path, campaign)
        if "GET" in route.methods:
            recorder.add(await client.get(path))
            if route.path == urls.CAMPAIGN:
                # The campaign page with each tab, and with the event details.
                for tab in TABS:
                    recorder.add(await client.get(tab_path(campaign["id"], tab)))
        if "POST" in route.methods:
            # An empty form: the page refuses it or the api does.
            recorder.add(await client.post(path, data={FORM_TOKEN_FIELD: token}))
    recorder.add(await client.get("/no-such-page"))
    recorder.add(await client.get(urls.STYLESHEET))


async def test_no_secret_is_in_a_page_a_header_a_cookie_or_a_log_line(
    console_app: FastAPI,
    anonymous: httpx.AsyncClient,
    sign_in: Callable[..., Any],
    form_token: Callable[[httpx.AsyncClient], str],
    campaign: dict[str, Any],
    api_calls: ApiCalls,
    console_logs: io.StringIO,
    secrets: dict[str, str],
) -> None:
    _add_api_page(console_app)
    recorder = Recorder()
    client = anonymous
    recorder.add(await client.get(urls.LOGIN))
    recorder.add(await client.get(urls.CAMPAIGNS))
    # Refused logins: a wrong code, and the code of a different tester.
    recorder.add(await sign_in(client, TESTER, "a-wrong-access-code-000"))
    recorder.add(await sign_in(client, TESTER, OTHER_TESTER_CODE))
    recorder.add(await sign_in(client, OTHER_TESTER_CODE, TESTER_CODE))
    signed_in = recorder.add(await sign_in(client))
    assert signed_in.status_code == 303

    token = form_token(client)
    await _use_every_route(console_app, client, token, campaign, recorder)
    recorder.add(await client.post(urls.CAMPAIGNS))
    recorder.add(await client.post(urls.LOGOUT, data={FORM_TOKEN_FIELD: token}))

    # The checks read something: pages in the frame, the cookie, api calls and log lines.
    text = recorder.text()
    assert f"set-cookie: {SESSION_COOKIE}={TESTER}." in text
    assert f'<code id="tester">{TESTER}</code>' in text
    assert any(request.url.path == "/v1/campaigns" for request in api_calls.requests)
    logged = console_logs.getvalue()
    assert '"event": "api call"' in logged and '"event": "login refused"' in logged
    assert "HTTP Request: GET http://api.test/v1/campaigns" in logged

    _assert_absent(secrets, text, "a response of the console")
    _assert_absent(secrets, logged, "a log line of the console")
    for cookie in client.cookies.jar:
        _assert_absent(secrets, cookie.value or "", "a cookie value")


async def test_no_secret_is_shown_or_logged_when_the_api_answers_with_an_error(
    console_settings: ConsoleSettings,
    build_console: BuildConsole,
    console_client: Callable[[FastAPI], httpx.AsyncClient],
    sign_in: Callable[..., Any],
    campaign: dict[str, Any],
    api_calls: ApiCalls,
    console_logs: io.StringIO,
    secrets: dict[str, str],
) -> None:
    # The api refuses the key of this console, so each of its calls is an error answer.
    settings = console_settings.model_copy(update={"api_key": SecretStr(WRONG_API_KEY)})
    app = build_console(settings)
    _add_api_page(app)
    secrets = secrets | {"the API key of this console": WRONG_API_KEY}
    recorder = Recorder()
    client = console_client(app)
    assert (await sign_in(client)).status_code == 303
    cookie = client.cookies.get(SESSION_COOKIE)
    assert cookie
    token = build_auth(
        testers=settings.testers.get_secret_value(),
        session_secret=SESSION_SECRET,
        session_seconds=settings.session_seconds,
    ).form_token(cookie)

    await _use_every_route(app, client, token, campaign, recorder)

    refused = await client.get("/test/api")
    recorder.add(refused)
    # The page shows the api's error code; it does not show what the console sent.
    assert refused.status_code == 502
    assert 'data-error-code="unauthorized"' in refused.text
    assert api_calls.last.headers["Authorization"] == f"Bearer {WRONG_API_KEY}"
    logged = console_logs.getvalue()
    assert '"status": 401' in logged

    _assert_absent(secrets, recorder.text(), "a response of the console")
    _assert_absent(secrets, logged, "a log line of the console")


async def test_an_api_error_never_carries_what_the_console_sent(
    console_app: FastAPI, secrets: dict[str, str]
) -> None:
    api: ApiClient = console_app.state.api.for_tester(TESTER)
    with pytest.raises(ApiError) as raised:
        await api.get_campaign("00000000-0000-0000-0000-000000000000")
    shown = f"{raised.value} {raised.value.code} {json.dumps(raised.value.details)}"
    _assert_absent(secrets, shown, "an api error")
    _assert_absent(secrets, f"{api!r} {api}", "the repr of the api client")


def test_a_secret_in_a_log_record_of_any_library_is_masked(
    console_app: FastAPI, console_logs: io.StringIO, secrets: dict[str, str]
) -> None:
    library = logging.getLogger("uvicorn.error")
    for name, value in secrets.items():
        library.warning("%s: Authorization: Bearer %s", name, value)
        library.warning("a field", extra={"field": {"value": value}})
        try:
            raise RuntimeError(f"failed with {value}")
        except RuntimeError:
            library.exception("an exception")
    logged = console_logs.getvalue()
    assert logged.count("[REDACTED]") >= 3 * len(secrets)
    assert "the session key" in logged and "RuntimeError" in logged
    _assert_absent(secrets, logged, "a log line of the console")


def test_the_settings_and_the_login_do_not_show_a_secret_in_a_repr(
    console_settings: ConsoleSettings, secrets: dict[str, str]
) -> None:
    auth = build_auth(
        testers=console_settings.testers.get_secret_value(),
        session_secret=SESSION_SECRET,
        session_seconds=console_settings.session_seconds,
    )
    shown = f"{console_settings!r} {console_settings} {console_settings.model_dump_json()}"
    _assert_absent(secrets, shown + repr(auth) + str(auth), "a repr")
    assert OTHER_TESTER not in repr(auth)
