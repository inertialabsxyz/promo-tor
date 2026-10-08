"""EV-16 — No console without a login.

No console page or action other than the login page is served without a valid tester session. A
forged or expired session, and the session of a tester who was removed, are refused. A request
that changes state without the console's own token is refused. With no testers configured the
console does not start (requirements FR-21; architecture §20.2, §20.6).

The route checks are loops over every route that the app registers, so they cover the pages of
each page module with no change to this file.
"""

from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from starlette.routing import Mount
from tests.console.conftest import *  # noqa: F403  (the console fixtures)
from tests.console.conftest import (
    CONSOLE_URL,
    OTHER_TESTER,
    OTHER_TESTER_CODE,
    SESSION_SECRET,
    TESTER,
    TESTER_CODE,
    ApiCalls,
    console_path,
    console_routes,
)
from tests.fakes.clock import FakeClock

from promotor.console import urls
from promotor.console.app import create_app
from promotor.console.auth import FORM_TOKEN_FIELD, SESSION_COOKIE, AuthConfigError, build_auth
from promotor.console.pages.campaigns import CHANNEL_TABS, EVENT_TAB, TAB_FIELD
from promotor.console.settings import ConsoleSettings

# The only routes that need no session (architecture §20.2). `/static/*` is a mount.
OPEN_ROUTES = {("GET", urls.LOGIN), ("POST", urls.LOGIN), ("GET", urls.HEALTHZ)}


def _guarded(app: FastAPI) -> list[tuple[str, str]]:
    """(method, path) of every route of the app that is not open."""
    found = [
        (method, console_path(route.path))
        for route in console_routes(app)
        for method in sorted(route.methods)
        if (method, route.path) not in OPEN_ROUTES
    ]
    # Every page module registered its routes: the loops below are not empty.
    assert len(found) >= 20
    # The campaign page with each tab: a tab is the same route with the tab in the address.
    page = console_path(urls.CAMPAIGN)
    tabs = (*(key for key, _ in CHANNEL_TABS), EVENT_TAB)
    found.extend(("GET", f"{page}?{TAB_FIELD}={tab}") for tab in tabs)
    return found


def _is_refused(method: str, response: httpx.Response) -> bool:
    """A page request goes to the login page; a request that changes state is a `401`."""
    if method == "GET":
        return response.status_code == 303 and response.headers["location"] == urls.LOGIN
    return response.status_code == 401


def _with_session(client: httpx.AsyncClient, cookie: str) -> httpx.AsyncClient:
    client.cookies.set(SESSION_COOKIE, cookie, domain=CONSOLE_URL.removeprefix("https://"))
    return client


def _auth(testers: str, secret: str = SESSION_SECRET) -> Any:
    return build_auth(testers=testers, session_secret=secret, session_seconds=604800)


BOTH = f"{TESTER}:{TESTER_CODE},{OTHER_TESTER}:{OTHER_TESTER_CODE}"


def test_only_the_login_the_health_check_and_the_static_files_are_open(
    console_app: FastAPI,
) -> None:
    mounts = [route for route in console_app.routes if isinstance(route, Mount)]
    assert [mount.path for mount in mounts] == [urls.STATIC]
    registered = {
        (method, route.path) for route in console_routes(console_app) for method in route.methods
    }
    assert OPEN_ROUTES <= registered
    # A browser form sends `GET` or `POST` only; the guard gives each its check.
    assert {method for method, _ in registered} == {"GET", "POST"}


async def test_no_route_is_served_without_a_session(
    console_app: FastAPI, anonymous: httpx.AsyncClient, api_calls: ApiCalls
) -> None:
    for method, path in _guarded(console_app):
        response = await anonymous.request(method, path)
        assert _is_refused(method, response), (method, path, response.status_code)
        assert "set-cookie" not in response.headers
    assert len(api_calls) == 0


async def test_a_form_token_does_not_replace_the_session(
    console_app: FastAPI,
    console: httpx.AsyncClient,
    anonymous: httpx.AsyncClient,
    form_token: Callable[[httpx.AsyncClient], str],
    api_calls: ApiCalls,
) -> None:
    token = form_token(console)
    for method, path in _guarded(console_app):
        if method == "POST":
            response = await anonymous.post(path, data={FORM_TOKEN_FIELD: token})
            assert response.status_code == 401, path
    assert len(api_calls) == 0


@pytest.mark.parametrize(
    "forge",
    [
        # Signed with a different session key.
        lambda now: _auth(BOTH, "another-session-secret-0123456789abcdef").issue(TESTER, now),
        # Signed for a different access code.
        lambda now: _auth(f"{TESTER}:another-access-code-000000").issue(TESTER, now),
        # A valid cookie of one tester with the name of the other.
        lambda now: _auth(BOTH).issue(OTHER_TESTER, now).replace(OTHER_TESTER, TESTER, 1),
        # A valid cookie with a later expiry time.
        lambda now: _later(_auth(BOTH).issue(TESTER, now)),
        lambda now: f"{TESTER}.{int(now) + 3600}.",
        lambda now: f"{TESTER}.{int(now) + 3600}.{'0' * 64}",
        lambda now: TESTER,
        lambda now: "..",
    ],
)
async def test_a_forged_session_is_refused(
    console_app: FastAPI,
    anonymous: httpx.AsyncClient,
    clock: FakeClock,
    api_calls: ApiCalls,
    forge: Callable[[float], str],
) -> None:
    client = _with_session(anonymous, forge(clock.now().timestamp()))
    for method, path in _guarded(console_app):
        response = await client.request(method, path)
        assert _is_refused(method, response), (method, path, response.status_code)
    assert len(api_calls) == 0


def _later(cookie: str) -> str:
    name, expires, signature = cookie.split(".")
    return f"{name}.{int(expires) + 3600}.{signature}"


async def test_an_expired_session_is_refused(
    console_app: FastAPI, console: httpx.AsyncClient, clock: FakeClock, api_calls: ApiCalls
) -> None:
    routes = _guarded(console_app)
    clock.advance(timedelta(days=7))
    for method, path in routes:
        response = await console.request(method, path)
        assert _is_refused(method, response), (method, path, response.status_code)
    assert len(api_calls) == 0


@pytest.mark.parametrize(
    "testers",
    [
        # The tester was removed from the configuration.
        f"{OTHER_TESTER}:{OTHER_TESTER_CODE}",
        # The tester has a new access code.
        f"{TESTER}:a-new-access-code-0123456789,{OTHER_TESTER}:{OTHER_TESTER_CODE}",
    ],
)
async def test_the_session_of_a_removed_tester_is_refused_immediately(
    console: httpx.AsyncClient,
    console_settings: ConsoleSettings,
    build_console: Callable[[ConsoleSettings], FastAPI],
    console_client: Callable[[FastAPI], httpx.AsyncClient],
    api_calls: ApiCalls,
    testers: str,
) -> None:
    cookie = console.cookies.get(SESSION_COOKIE)
    assert cookie
    # The console starts again with the changed configuration; the browser has the old cookie.
    changed = build_console(console_settings.model_copy(update={"testers": SecretStr(testers)}))
    client = _with_session(console_client(changed), cookie)
    for method, path in _guarded(changed):
        response = await client.request(method, path)
        assert _is_refused(method, response), (method, path, response.status_code)
    assert len(api_calls) == 0


async def test_each_post_without_its_form_token_is_a_403(
    console_app: FastAPI,
    console: httpx.AsyncClient,
    console_client: Callable[[], httpx.AsyncClient],
    sign_in: Callable[..., Any],
    form_token: Callable[[httpx.AsyncClient], str],
    api_calls: ApiCalls,
) -> None:
    other = console_client()
    await sign_in(other, OTHER_TESTER, OTHER_TESTER_CODE)
    posts = [path for method, path in _guarded(console_app) if method == "POST"]
    assert urls.LOGOUT in posts
    wrong_tokens: list[dict[str, str]] = [
        {},
        {FORM_TOKEN_FIELD: ""},
        {FORM_TOKEN_FIELD: "0" * 64},
        {FORM_TOKEN_FIELD: "tökén"},
        # The token of the session of a different tester.
        {FORM_TOKEN_FIELD: form_token(other)},
    ]
    for path in posts:
        for data in wrong_tokens:
            response = await console.post(path, data=data)
            assert response.status_code == 403, (path, data)
        # The token is read from the form only: another site can set neither.
        token = form_token(console)
        in_query = await console.post(path, params={FORM_TOKEN_FIELD: token})
        in_json = await console.post(path, json={FORM_TOKEN_FIELD: token})
        assert in_query.status_code == 403 and in_json.status_code == 403, path
    assert len(api_calls) == 0
    # The session is still there: a refused logout did not remove the cookie.
    assert console.cookies.get(SESSION_COOKIE)


async def test_a_valid_session_and_form_token_pass_the_guard(
    console_app: FastAPI,
    console: httpx.AsyncClient,
    form_token: Callable[[httpx.AsyncClient], str],
) -> None:
    for method, path in _guarded(console_app):
        if path == urls.LOGOUT:
            continue
        data = {FORM_TOKEN_FIELD: form_token(console)} if method == "POST" else None
        response = await console.request(method, path, data=data)
        assert response.status_code not in (401, 403), (method, path)
        assert response.headers.get("location") != urls.LOGIN, (method, path)


async def test_no_get_route_changes_state(
    console_app: FastAPI,
    console: httpx.AsyncClient,
    campaign: dict[str, Any],
    api_calls: ApiCalls,
) -> None:
    for route in console_routes(console_app):
        if "GET" in route.methods:
            await console.get(console_path(route.path, campaign))
    # Each tab of the campaign page. The confirmation of "Stop all planned posts" is a `GET`
    # route too, and it is in the loop above: to read it stops nothing.
    for tab in (*(key for key, _ in CHANNEL_TABS), EVENT_TAB):
        page = await console.get(f"{urls.campaign(campaign['id'])}?{TAB_FIELD}={tab}")
        assert page.status_code == 200, tab
    assert any(request.url.path.endswith(campaign["id"]) for request in api_calls.requests)
    # A page only reads the api. Each change is a `POST` with the form token.
    assert {request.method for request in api_calls.requests} <= {"GET"}


@pytest.mark.parametrize(
    ("testers", "session_secret"),
    [
        ("", SESSION_SECRET),
        (" , ", SESSION_SECRET),
        ("ana", SESSION_SECRET),
        (f"Ana:{TESTER_CODE}", SESSION_SECRET),
        (f"{'a' * 33}:{TESTER_CODE}", SESSION_SECRET),
        (f"ana maria:{TESTER_CODE}", SESSION_SECRET),
        (f":{TESTER_CODE}", SESSION_SECRET),
        (f"{TESTER}:short-code-15ch", SESSION_SECRET),
        (f"{TESTER}:{TESTER_CODE},{TESTER}:{OTHER_TESTER_CODE}", SESSION_SECRET),
        (BOTH, ""),
        (BOTH, "a" * 31),
    ],
)
def test_the_console_does_not_start_without_a_valid_login(
    console_settings: ConsoleSettings, testers: str, session_secret: str
) -> None:
    settings = console_settings.model_copy(
        update={"testers": SecretStr(testers), "session_secret": SecretStr(session_secret)}
    )
    with pytest.raises(AuthConfigError) as raised:
        create_app(settings)
    # The error names the setting and shows no part of its value.
    assert "PROMOTOR_CONSOLE_" in str(raised.value)
    assert TESTER_CODE not in str(raised.value) and OTHER_TESTER_CODE not in str(raised.value)
