"""The pages of the console together (Phase B.1d; architecture §20.3, §20.4).

The campaign pages and the connection, proposal and host stand-in pages were built at the same
time, and each links to the other's pages with the names of `console/urls.py`. These tests follow
each link and each form of each page to a route that is there, and prove that no route is a
stub.
"""

import re
from datetime import timedelta
from html import unescape
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.routing import Match

from promotor.config import Settings
from promotor.console import urls
from promotor.console.app import PAGE_ROUTERS
from promotor.console.auth import FORM_TOKEN_FIELD
from promotor.console.pages.campaigns import EVENT_TAB, tab_path
from promotor.runtime import Runtime
from promotor.schemas.enums import ProposalKind
from tests.agenting import agent_on, propose, propose_new_post
from tests.console.conftest import console_path, console_routes
from tests.emailing import connect_email
from tests.fakes.clock import FakeClock
from tests.helpers import Org, approve, find_item

# The page that a signed-in tester starts on.
START = urls.CAMPAIGNS
# A link or a form of a page: the address is a path of the console itself.
_LINK = re.compile(r'<a\b[^>]*\bhref="([^"]*)"')
_IMAGE = re.compile(r'<img\b[^>]*\bsrc="([^"]*)"')
_FORM = re.compile(r'<form\b[^>]*\baction="([^"]*)"')


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return agent_on(settings)


@pytest.fixture
async def world(
    rt: Runtime, client: httpx.AsyncClient, org: Org, campaign: dict[str, Any], clock: FakeClock
) -> dict[str, Any]:
    """A campaign with what makes each link and each form of the console show: an open proposal
    for one of its items, an open proposal with content, a connection, and items in the statuses
    that permit each action. A page shows only the actions that the status of an item permits:
    a draft (approve, the slot, cancel), a scheduled item (pause, publish now) and a paused item
    (resume)."""
    await approve(client, org, find_item(campaign, "social", "x", "lastcall"))
    paused = find_item(campaign, "social", "instagram", "lastcall")
    await approve(client, org, paused)
    held = await client.post(f"/v1/items/{paused['id']}/pause", headers=org.headers)
    assert held.status_code == 200, held.text
    await propose(
        rt,
        campaign,
        kind=ProposalKind.RESCHEDULE,
        target_item_id=find_item(campaign, "social", "x", "mid")["id"],
        proposed_scheduled_at=clock.now() + timedelta(hours=6),
    )
    await propose_new_post(rt, campaign, clock.now() + timedelta(hours=6))
    await connect_email(client, org)
    return campaign


def _pattern_of(app: FastAPI, method: str, path: str) -> str | None:
    """The route pattern of the console that serves this method and path."""
    # The address of a tab has a query (`?tab=x`), and the address of one item on a tab has a
    # fragment. A route matches the path only.
    scope = {"type": "http", "method": method, "path": urlsplit(path).path, "root_path": ""}
    for route in console_routes(app):
        if route.matches(scope)[0] == Match.FULL:
            return route.path
    return None


def _addresses(pattern: re.Pattern[str], page: httpx.Response) -> set[str]:
    return {unescape(address) for address in pattern.findall(page.text)}


async def test_each_link_and_each_form_of_each_page_goes_to_a_route_that_is_there(
    console: httpx.AsyncClient, console_app: FastAPI, world: dict[str, Any]
) -> None:
    to_read, pages, forms = [START], dict[str, str](), dict[str, str]()
    while to_read:
        path = to_read.pop()
        if path in pages:
            continue
        pattern = _pattern_of(console_app, "GET", path)
        assert pattern is not None, f"a page links to {path}, which no route serves"
        page = await console.get(path)
        assert page.status_code == 200, (path, page.status_code)
        pages[path] = pattern
        if not page.headers["content-type"].startswith("text/html"):
            continue
        for address in _addresses(_LINK, page) | _addresses(_IMAGE, page):
            # An address of another site (the link to a published post) is not followed.
            if address.startswith("/") and not address.startswith(urls.STATIC + "/"):
                to_read.append(address)
        for action in _addresses(_FORM, page):
            found = _pattern_of(console_app, "POST", action)
            assert found is not None, f"{path} has a form to {action}, which no route serves"
            forms[action] = found

    campaign_id = world["id"]
    # The pages of the two parts link to each other: the frame and the campaign page give the
    # proposals and the host stand-in, and a proposal gives the page of its item.
    assert {
        urls.CAMPAIGNS,
        urls.CAMPAIGN_NEW,
        urls.CONNECTIONS,
        urls.campaign(campaign_id),
        urls.proposals(campaign_id),
        urls.standin(campaign_id),
        urls.item(campaign_id, find_item(world, "social", "x", "mid")["id"]),
        # Each tab of the campaign page, the event details and the confirmation of "Stop all
        # planned posts" (issue 49).
        *(tab_path(campaign_id, tab) for tab in ("instagram", "x", "email", "landing", EVENT_TAB)),
        urls.kill_switch(campaign_id),
    } <= set(pages)
    # A tester gets to each page and to each action of each page module from the first page.
    routes = [route for router in PAGE_ROUTERS for route in router.routes]
    assert all(isinstance(route, APIRoute) for route in routes)
    gets = {route.path for route in routes if "GET" in route.methods}  # type: ignore[attr-defined]  # each is an `APIRoute`
    posts = {route.path for route in routes if "POST" in route.methods}  # type: ignore[attr-defined]  # each is an `APIRoute`
    assert gets == set(pages.values())
    assert posts | {urls.LOGOUT} == set(forms.values())


async def test_no_route_of_the_console_is_a_stub(
    console: httpx.AsyncClient, console_app: FastAPI, world: dict[str, Any], form_token: Any
) -> None:
    routes = [
        (method, route.path)
        for route in console_routes(console_app)
        for method in sorted(route.methods)
    ]
    assert len(routes) >= 25
    # The logout goes last: it ends the session that the other routes need.
    routes.sort(key=lambda entry: entry[1] == urls.LOGOUT)
    for method, pattern in routes:
        data = {FORM_TOKEN_FIELD: form_token(console)} if method == "POST" else None
        response = await console.request(method, console_path(pattern, world), data=data)
        assert response.status_code != 501, (method, pattern)
        # The route did its work or refused the empty form: it did not fail. The login form
        # with no name and no code is a `401`.
        refused_login = (method, pattern) == ("POST", urls.LOGIN)
        expected = (401,) if refused_login else (200, 303, 400, 404, 409)
        assert response.status_code in expected, (method, pattern, response.status_code)
