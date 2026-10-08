"""EV-15 — The console is only a client: the campaign pages.

For each page and each action of `console/pages/campaigns.py`, the requests that reach the api
are the calls in the table of architecture §20.3, and no other (requirements D11, FR-20, NFR-9;
architecture §20.3, §20.6).

The approval is the important case (D2, EV-2). The approve call carries the content hash and the
facts version that the page showed. When the item changed after the page was shown, the call
still carries the old values, the api answers `409`, and nothing is approved.
"""

import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from fastapi.routing import APIRoute
from tests.console.conftest import *  # noqa: F403  (the console fixtures)
from tests.console.conftest import TESTER, ApiCalls, PageForm
from tests.helpers import Org, find_item, get_item
from tests.scheduling import fake_channel, fake_only, tick

from promotor import signing
from promotor.api.app import create_app as create_api_app
from promotor.config import Settings
from promotor.console import urls
from promotor.console.pages import campaigns
from promotor.console.pages.campaigns import EVENT_TAB, tab_path
from promotor.runtime import Runtime

# Page or action of the console → the calls of architecture §20.3 that it makes, in order.
CALLS: dict[tuple[str, str], list[tuple[str, str]]] = {
    ("GET", urls.CAMPAIGNS): [("GET", "/v1/campaigns")],
    # The form is a page of the console only.
    ("GET", urls.CAMPAIGN_NEW): [],
    ("POST", urls.CAMPAIGNS): [("POST", "/v1/campaigns")],
    ("GET", urls.CAMPAIGN): [("GET", "/v1/campaigns/{campaign_id}")],
    ("GET", urls.ITEM): [("GET", "/v1/campaigns/{campaign_id}")],
    ("GET", urls.POSTER): [("GET", "/v1/blobs/{sha256}")],
    ("POST", urls.ITEM_CONTENT): [("PUT", "/v1/items/{item_id}/content")],
    ("POST", urls.ASSET_REGENERATE): [
        ("POST", "/v1/campaigns/{campaign_id}/assets/{asset}/regenerate")
    ],
    ("POST", urls.ITEM_APPROVE): [("POST", "/v1/items/{item_id}/approve")],
    ("POST", urls.ITEM_SCHEDULE): [("PUT", "/v1/items/{item_id}/schedule")],
    ("POST", urls.ITEM_PUBLISH_NOW): [("PUT", "/v1/items/{item_id}/schedule")],
    ("POST", urls.ITEM_PAUSE): [("POST", "/v1/items/{item_id}/pause")],
    ("POST", urls.ITEM_RESUME): [("POST", "/v1/items/{item_id}/resume")],
    ("POST", urls.ITEM_CANCEL): [("POST", "/v1/items/{item_id}/cancel")],
    # The confirmation of the kill switch ("Stop all planned posts") reads the campaign and
    # changes nothing.
    ("GET", urls.KILL_SWITCH): [("GET", "/v1/campaigns/{campaign_id}")],
    # The kill switch of the api is for an event; the campaign gives the reference of its event.
    ("POST", urls.KILL_SWITCH): [
        ("GET", "/v1/campaigns/{campaign_id}"),
        ("POST", "/v1/events/{host_event_ref}/cancel-pending"),
    ],
}


@pytest.fixture
def settings(settings: Settings) -> Settings:
    # Every item goes to the recording fake channel.
    return fake_only(settings)


def test_each_route_of_the_campaign_pages_is_in_the_table() -> None:
    routes = [route for route in campaigns.router.routes if isinstance(route, APIRoute)]
    assert len(routes) == len(campaigns.router.routes)
    assert {(method, route.path) for route in routes for method in route.methods} == set(CALLS)


def test_each_call_of_the_table_is_a_call_of_the_public_api(rt: Runtime) -> None:
    paths: dict[str, dict[str, Any]] = create_api_app(rt).openapi()["paths"]
    contract = {(method.upper(), path) for path, methods in paths.items() for method in methods}
    used = {call for calls in CALLS.values() for call in calls}
    assert len(used) == 12
    assert used <= contract
    # No `GET` of the console changes state (architecture §20.2).
    for (method, _), calls in CALLS.items():
        if method == "GET":
            assert all(call_method == "GET" for call_method, _ in calls)
    # FR-20 names the kill switch for an event only.
    assert ("POST", "/v1/organisation/cancel-pending") not in used


class Checker:
    """Runs one page or action of the console and checks every request that reached the api."""

    def __init__(self, calls: ApiCalls, org: Org) -> None:
        self.calls, self.org = calls, org
        self.seen: set[tuple[str, str]] = set()

    async def run(
        self, route: tuple[str, str], send: Awaitable[httpx.Response], **values: Any
    ) -> list[httpx.Request]:
        self.calls.clear()
        response = await send
        assert response.status_code in (200, 303), (route, response.status_code, response.text)
        expected = [f"{method} {path.format(**values)}" for method, path in CALLS[route]]
        assert self.calls.lines() == expected, route
        for request in self.calls.requests:
            assert request.headers["Authorization"] == f"Bearer {self.org.api_key}"
            # The tester's name is the actor of each call (§19 item 53).
            assert request.headers["X-Actor"] == TESTER, route
            assert signing.SIGNATURE_HEADER not in request.headers, route
        self.seen.add(route)
        return list(self.calls.requests)


async def test_each_page_and_action_sends_the_calls_of_the_table(
    console: httpx.AsyncClient,
    read_form: Callable[..., Awaitable[PageForm]],
    send_form: Callable[..., Awaitable[httpx.Response]],
    api_calls: ApiCalls,
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
) -> None:
    checker = Checker(api_calls, org)

    # --- The list and a new campaign ---
    await checker.run(("GET", urls.CAMPAIGNS), console.get(urls.CAMPAIGNS))
    await checker.run(("GET", urls.CAMPAIGN_NEW), console.get(urls.CAMPAIGN_NEW))
    form = await read_form(urls.CAMPAIGN_NEW, urls.CAMPAIGNS)
    typed = {
        "title": "Console Jazz Night",
        "description": "An evening of jazz in the courtyard.",
        "eventDate": "2026-12-01T19:30",
        "time_zone": "Europe/Madrid",
        "venue": "The Courtyard",
        "email_list_id": "aud_123",
    }
    (request,) = await checker.run(("POST", urls.CAMPAIGNS), send_form(form, typed))
    sent = json.loads(request.content)
    ref = sent["event"]["host_event_ref"]
    assert sent == {
        "event": {
            "host_event_ref": ref,
            "title": "Console Jazz Night",
            "description": "An evening of jazz in the courtyard.",
            "eventDate": "2026-12-01T19:30:00+01:00",
            "venue": "The Courtyard",
        },
        "email_list_id": "aud_123",
        "options": {"brand_voice_examples": []},
    }

    listed = await client.get("/v1/campaigns", params={"host_event_ref": ref}, headers=org.headers)
    campaign_id = listed.json()["campaigns"][0]["id"]
    read = await client.get(f"/v1/campaigns/{campaign_id}", headers=org.headers)
    campaign: dict[str, Any] = read.json()
    assert campaign["created_by"] == TESTER
    page = urls.campaign(campaign_id)
    post = find_item(campaign, "social", "x", "mid")
    other = find_item(campaign, "social", "x", "lastcall")
    item_id = post["id"]
    sha256 = find_item(campaign, "poster")["content"]["sha256"]

    # --- The pages of one campaign ---
    await checker.run(("GET", urls.CAMPAIGN), console.get(page), campaign_id=campaign_id)
    item_page = urls.item(campaign_id, item_id)
    await checker.run(("GET", urls.ITEM), console.get(item_page), campaign_id=campaign_id)
    await checker.run(("GET", urls.POSTER), console.get(urls.poster(sha256)), sha256=sha256)

    # --- Edit and regenerate ---
    form = await read_form(item_page, urls.item_content(campaign_id, item_id))
    (request,) = await checker.run(
        ("POST", urls.ITEM_CONTENT), send_form(form, {"text": "A new text"}), item_id=item_id
    )
    assert json.loads(request.content) == {"content": {"text": "A new text"}}

    # The regenerate forms are in the event details of the campaign page.
    form = await read_form(
        tab_path(campaign_id, EVENT_TAB), urls.asset_regenerate(campaign_id, "email")
    )
    (request,) = await checker.run(
        ("POST", urls.ASSET_REGENERATE),
        send_form(form, {"tweak_hint": "Make it shorter"}),
        campaign_id=campaign_id,
        asset="email",
    )
    assert json.loads(request.content) == {"tweak_hint": "Make it shorter"}

    # --- Approve: one call, with the two values of the page. No read comes before it. ---
    form = await read_form(page, urls.item_approve(campaign_id, item_id))
    shown = await get_item(client, org, item_id)
    assert shown["content"] == {"text": "A new text"}
    (request,) = await checker.run(("POST", urls.ITEM_APPROVE), send_form(form), item_id=item_id)
    assert json.loads(request.content) == {
        "content_hash": shown["content_hash"],
        "facts_version": shown["facts_version"],
    }
    approved = await get_item(client, org, item_id)
    assert approved["approval"]["approved_by"] == TESTER
    assert approved["approval"]["content_hash"] == shown["content_hash"]

    # --- The slot ---
    form = await read_form(page, urls.item_schedule(campaign_id, item_id))
    (request,) = await checker.run(
        ("POST", urls.ITEM_SCHEDULE),
        send_form(form, {"scheduled_at": "2026-11-20T10:00", "time_zone": "Europe/Madrid"}),
        item_id=item_id,
    )
    assert json.loads(request.content) == {
        "scheduled_at": "2026-11-20T10:00:00+01:00",
        "publish_now": False,
    }

    # --- Pause, resume, publish now ---
    form = await read_form(page, urls.item_pause(campaign_id, item_id))
    (request,) = await checker.run(("POST", urls.ITEM_PAUSE), send_form(form), item_id=item_id)
    assert request.content == b""
    form = await read_form(page, urls.item_resume(campaign_id, item_id))
    (request,) = await checker.run(("POST", urls.ITEM_RESUME), send_form(form), item_id=item_id)
    assert request.content == b""
    form = await read_form(page, urls.item_publish_now(campaign_id, item_id))
    (request,) = await checker.run(
        ("POST", urls.ITEM_PUBLISH_NOW), send_form(form), item_id=item_id
    )
    assert json.loads(request.content) == {"publish_now": True}
    await tick(rt)
    # What the fake channel got is the content that the tester approved (EV-2).
    (call,) = fake_channel(rt).calls
    assert (await get_item(client, org, item_id))["status"] == "published"
    assert shown["content"]["text"] in str(call)

    # --- Cancel one item, then the kill switch ---
    form = await read_form(page, urls.item_cancel(campaign_id, other["id"]))
    (request,) = await checker.run(("POST", urls.ITEM_CANCEL), send_form(form), item_id=other["id"])
    assert request.content == b""
    # The campaign page links to the confirmation, and the form of the confirmation stops the
    # posts.
    confirmation = urls.kill_switch(campaign_id)
    await checker.run(("GET", urls.KILL_SWITCH), console.get(confirmation), campaign_id=campaign_id)
    form = await read_form(confirmation, urls.kill_switch(campaign_id))
    _, request = await checker.run(
        ("POST", urls.KILL_SWITCH), send_form(form), campaign_id=campaign_id, host_event_ref=ref
    )
    assert request.content == b""

    assert checker.seen == set(CALLS)


async def test_an_approval_carries_the_hash_that_the_page_showed_when_the_item_changed(
    read_form: Callable[..., Awaitable[PageForm]],
    send_form: Callable[..., Awaitable[httpx.Response]],
    api_calls: ApiCalls,
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
) -> None:
    # The announce post is published at once when it is approved.
    post = find_item(campaign, "social", "x", "announce")
    form = await read_form(
        urls.campaign(campaign["id"]), urls.item_approve(campaign["id"], post["id"])
    )
    # The item changes after the page was shown.
    edited = await client.put(
        f"/v1/items/{post['id']}/content",
        json={"content": {"text": "A text that the tester did not see"}},
        headers=org.headers,
    )
    assert edited.status_code == 200
    current_hash = edited.json()["content_hash"]
    assert current_hash != post["content_hash"]

    api_calls.clear()
    response = await send_form(form)

    # The first call is the approval, with the old hash. The console read nothing before it:
    # it did not replace the hash of the page with the current one (D2).
    first = api_calls.requests[0]
    assert (first.method, first.url.path) == ("POST", f"/v1/items/{post['id']}/approve")
    assert json.loads(first.content) == {
        "content_hash": post["content_hash"],
        "facts_version": post["facts_version"],
    }
    # The api answered `409`. Only then the console read the campaign, to show the content.
    assert api_calls.lines() == [
        f"POST /v1/items/{post['id']}/approve",
        f"GET /v1/campaigns/{campaign['id']}",
    ]
    assert response.status_code == 409
    assert "The content changed. Look again." in response.text
    assert "A text that the tester did not see" in response.text

    # Nothing is approved, and nothing is published (EV-1, EV-2).
    after = await get_item(client, org, post["id"])
    assert after["status"] == "draft" and after["approval"] is None
    assert after["content_hash"] == current_hash
    await tick(rt)
    assert fake_channel(rt).calls == []


async def test_an_approval_carries_the_facts_version_that_the_page_showed(
    read_form: Callable[..., Awaitable[PageForm]],
    send_form: Callable[..., Awaitable[httpx.Response]],
    api_calls: ApiCalls,
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    signed_post: Any,
) -> None:
    post = find_item(campaign, "social", "x", "announce")
    form = await read_form(
        urls.campaign(campaign["id"]), urls.item_approve(campaign["id"], post["id"])
    )
    # The host changes a fact of the event after the page was shown. The text of the item
    # does not change, so its hash is the same (architecture §5).
    change = {"delivery_id": "d-1", "type": "updated", "event": {**event, "price": "€15"}}
    assert (await signed_post("/v1/events/evt-1001/changes", change)).status_code == 200
    assert (await get_item(client, org, post["id"]))["content_hash"] == post["content_hash"]

    api_calls.clear()
    response = await send_form(form)

    first = api_calls.requests[0]
    assert (first.method, first.url.path) == ("POST", f"/v1/items/{post['id']}/approve")
    assert json.loads(first.content) == {"content_hash": post["content_hash"], "facts_version": 1}
    assert response.status_code == 409
    assert "The content changed. Look again." in response.text
    after = await get_item(client, org, post["id"])
    assert after["facts_version"] == 2 and after["approval"] is None
    assert after["status"] != "scheduled"
    await tick(rt)
    assert fake_channel(rt).calls == []
