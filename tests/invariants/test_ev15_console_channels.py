"""EV-15 — The console is only a client: the connection pages, the proposal pages and the host
stand-in forms.

For each action of these pages, the request that reaches the api is the one in the tables of
architecture §20.3 and §20.4: the same method and path, the console's API key, the tester as the
actor, and for the stand-in forms a valid signature of the exact body. The accept form sends the
hash that the page showed, and a changed proposal is refused with nothing approved (EV-12,
EV-13). Requirements D11, FR-20, FR-22, NFR-9.
"""

import json
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from tests.agenting import agent_on, propose, propose_new_post
from tests.console.conftest import *  # noqa: F403  (the console fixtures)
from tests.console.conftest import CONSOLE_URL, TESTER, ApiCalls, PageForm, console_routes
from tests.emailing import API_KEY, FROM_ADDRESS
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.promokit import FakePromoKit
from tests.fakes.x import FakeX
from tests.helpers import Org, approve, find_item, get_item
from tests.instagramming import instagram_settings
from tests.xposting import callback, state_of, x_settings, x_transport

from promotor import auth, signing
from promotor.config import Settings
from promotor.console import urls
from promotor.console.pages import connections, proposals, standin
from promotor.db.models import Approval
from promotor.runtime import Runtime
from promotor.schemas.enums import ProposalKind

PAGE_MODULES = (connections, proposals, standin)
# Every route of these three modules → the one call of architecture §20.3 or §20.4 that it makes
# (the pages also read, with `GET`). The test below keeps this table and the routes equal.
ACTIONS: dict[tuple[str, str], tuple[str, str]] = {
    ("GET", urls.CONNECTIONS): ("GET", "/v1/connections"),
    ("POST", urls.CONNECTION_EMAIL): ("PUT", "/v1/connections/email"),
    ("POST", urls.CONNECTION_OAUTH_START): ("POST", "/v1/connections/{channel}/oauth/start"),
    ("POST", urls.CONNECTION_DISCONNECT): ("DELETE", "/v1/connections/{channel}"),
    ("GET", urls.PROPOSALS): ("GET", "/v1/campaigns/{campaign_id}/proposals"),
    ("POST", urls.PROPOSAL_ACCEPT): ("POST", "/v1/proposals/{proposal_id}/accept"),
    ("POST", urls.PROPOSAL_REJECT): ("POST", "/v1/proposals/{proposal_id}/reject"),
    ("GET", urls.STANDIN): ("GET", "/v1/campaigns/{campaign_id}"),
    ("POST", urls.STANDIN_EVENT_CHANGE): ("POST", "/v1/events/{host_event_ref}/changes"),
    ("POST", urls.STANDIN_SALES): ("POST", "/v1/events/{host_event_ref}/sales"),
}
SIGNED = {urls.STANDIN_EVENT_CHANGE, urls.STANDIN_SALES}
REF = "evt-1001"


@pytest.fixture
def settings(settings: Settings) -> Settings:
    both = agent_on(instagram_settings(x_settings(settings)))
    # The console's connections page is a permitted return address (architecture §13).
    return both.model_copy(update={"oauth_return_origins": [CONSOLE_URL]})


@pytest.fixture
def x(clock: FakeClock) -> FakeX:
    return FakeX(clock)


@pytest.fixture
def transport(promokit: FakePromoKit, host: FakeHost, x: FakeX) -> httpx.MockTransport:
    return x_transport(promokit, host, x)


class Reach:
    """Checks the requests that an action sent to the api against the tables."""

    def __init__(self, calls: ApiCalls, org: Org, clock: FakeClock) -> None:
        self.calls, self.org, self.clock = calls, org, clock
        self.done: set[str] = set()

    def changes(self, since: int) -> list[httpx.Request]:
        """The requests since `since` that change state in the api."""
        return [r for r in self.calls.requests[since:] if r.method != "GET"]

    def check(self, route: str, since: int, **values: Any) -> httpx.Request:
        """The one state-changing request since `since` is the call of the table."""
        method, pattern = next(
            call for (m, r), call in ACTIONS.items() if r == route and m != "GET"
        )
        [request] = self.changes(since)
        assert (request.method, request.url.path) == (method, pattern.format(**values)), route
        self._headers(request, signed=route in SIGNED)
        self.done.add(route)
        return request

    def check_read(self, route: str, since: int, **values: Any) -> None:
        """A page: it sends `GET` requests only, and the first is the call of the table."""
        method, pattern = ACTIONS[("GET", route)]
        assert self.changes(since) == [], route
        first = self.calls.requests[since]
        assert (first.method, first.url.path) == (method, pattern.format(**values)), route
        self._headers(first, signed=False)
        self.done.add(route)

    def _headers(self, request: httpx.Request, *, signed: bool) -> None:
        assert request.headers["Authorization"] == f"Bearer {self.org.api_key}"
        assert request.headers["X-Actor"] == TESTER
        signature = request.headers.get(signing.SIGNATURE_HEADER)
        if signed:
            # Of the exact bytes that were sent, with the organisation's secret, at the clock's
            # time: the api cannot tell the console from the host.
            assert auth.verify_signature(
                self.org.inbound_secret, request.content, signature, self.clock.now(), 0
            )
        else:
            assert signature is None


@pytest.fixture
def reach(api_calls: ApiCalls, org: Org, clock: FakeClock) -> Reach:
    return Reach(api_calls, org, clock)


def test_the_actions_table_covers_each_route_of_the_three_page_modules(
    console_app: Any,
) -> None:
    modules = {module.__name__ for module in PAGE_MODULES}
    found = {
        (method, route.path)
        for route in console_routes(console_app)
        if route.endpoint.__module__ in modules
        for method in route.methods
    }
    assert found == set(ACTIONS)


# --- Connections ------------------------------------------------------------------------------


async def test_the_connection_pages_make_the_calls_of_the_table(
    console: httpx.AsyncClient,
    submit: Any,
    reach: Reach,
    api_calls: ApiCalls,
    client: httpx.AsyncClient,
    x: FakeX,
) -> None:
    since = len(api_calls)
    assert (await console.get(urls.CONNECTIONS)).status_code == 200
    reach.check_read(urls.CONNECTIONS, since)

    since = len(api_calls)
    sent = await submit(
        urls.CONNECTIONS,
        urls.CONNECTION_EMAIL,
        {"api_key": API_KEY, "from_address": FROM_ADDRESS},
    )
    assert sent.status_code == 303
    request = reach.check(urls.CONNECTION_EMAIL, since)
    # The key goes to the api as it was typed; the body has these two fields and no other.
    assert json.loads(request.content) == {"api_key": API_KEY, "from_address": FROM_ADDRESS}

    for channel in ("x", "instagram"):
        since = len(api_calls)
        started = await submit(urls.CONNECTIONS, urls.connection_oauth_start(channel))
        assert started.status_code == 303
        request = reach.check(urls.CONNECTION_OAUTH_START, since, channel=channel)
        # The one field of the body is the console's connections page (§20.3).
        assert json.loads(request.content) == {"return_url": CONSOLE_URL + urls.CONNECTIONS}
        # The browser goes to the platform, and the platform comes back to the api.
        assert started.headers["location"].startswith("https://")
        redirect_uri = httpx.URL(started.headers["location"]).params["redirect_uri"]
        assert redirect_uri.endswith(f"/v1/connections/{channel}/oauth/callback")
    # The callback is the api's, with no key and no console in the way. It sends the browser
    # back to the console's page, which then makes one call: `GET /v1/connections`.
    x_location = (await submit(urls.CONNECTIONS, urls.connection_oauth_start("x"))).headers[
        "location"
    ]
    back = await callback(client, state_of(x_location), x.authorize(x_location))
    assert back.status_code == 303
    since = len(api_calls)
    assert (await console.get(back.headers["location"])).status_code == 200
    reach.check_read(urls.CONNECTIONS, since)

    for channel in ("email", "x"):
        since = len(api_calls)
        done = await submit(urls.CONNECTIONS, urls.connection_disconnect(channel))
        assert done.status_code == 303
        request = reach.check(urls.CONNECTION_DISCONNECT, since, channel=channel)
        assert request.content == b""


# --- Proposals --------------------------------------------------------------------------------


async def test_the_proposal_pages_make_the_calls_of_the_table(
    console: httpx.AsyncClient,
    submit: Any,
    reach: Reach,
    api_calls: ApiCalls,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
) -> None:
    accepted = await propose_new_post(rt, campaign, clock.now() + timedelta(hours=6), "Accept me")
    rejected = await propose_new_post(rt, campaign, clock.now() + timedelta(hours=7), "Reject me")
    page = urls.proposals(campaign["id"])

    since = len(api_calls)
    assert (await console.get(page)).status_code == 200
    reach.check_read(urls.PROPOSALS, since, campaign_id=campaign["id"])

    since = len(api_calls)
    done = await submit(page, urls.proposal_accept(campaign["id"], accepted["id"]))
    assert done.status_code == 303
    request = reach.check(urls.PROPOSAL_ACCEPT, since, proposal_id=accepted["id"])
    # The hash is the one that the page showed, sent as `content_hash`; nothing else is sent.
    assert json.loads(request.content) == {"content_hash": accepted["proposed_content_hash"]}

    since = len(api_calls)
    done = await submit(
        page, urls.proposal_reject(campaign["id"], rejected["id"]), {"reason": "No discount"}
    )
    assert done.status_code == 303
    request = reach.check(urls.PROPOSAL_REJECT, since, proposal_id=rejected["id"])
    assert json.loads(request.content) == {"reason": "No discount"}


async def _approvals(rt: Runtime) -> int:
    async with rt.sessionmaker() as session:
        return await session.scalar(select(func.count()).select_from(Approval)) or 0


async def test_accepting_a_proposal_after_its_content_changed_is_refused_and_approves_nothing(
    console: httpx.AsyncClient,
    read_form: Callable[..., Any],
    send_form: Callable[..., Any],
    rt: Runtime,
    org: Org,
    client: httpx.AsyncClient,
    campaign: dict[str, Any],
    api_calls: ApiCalls,
    reach: Reach,
) -> None:
    """EV-12, EV-13: the console sends what the page showed, and the api refuses when it no
    longer holds; the console does not read the proposal again to make it fit."""
    target = find_item(campaign, "social", "x", "mid")
    proposal = await propose(
        rt,
        campaign,
        kind=ProposalKind.REWRITE,
        target_item_id=target["id"],
        proposed_content={"text": "The agent's rewrite"},
    )
    form: PageForm = await read_form(
        urls.proposals(campaign["id"]), urls.proposal_accept(campaign["id"], proposal["id"])
    )
    shown = form.fields["proposed_content_hash"]
    assert shown == proposal["proposed_content_hash"]
    changed = await client.put(
        f"/v1/items/{target['id']}/content",
        json={"content": {"text": "Staff changed the item"}},
        headers=org.headers,
    )
    assert changed.status_code == 200, changed.text
    approvals_before = await _approvals(rt)

    since = len(api_calls)
    refused = await send_form(form)
    assert refused.status_code == 409
    assert 'data-error-code="proposal_stale"' in refused.text
    request = reach.check(urls.PROPOSAL_ACCEPT, since, proposal_id=proposal["id"])
    # The same hash as the page showed: no read of the proposal came before this call.
    assert json.loads(request.content) == {"content_hash": shown}
    assert api_calls.requests[since] is request
    assert await _approvals(rt) == approvals_before
    item = await get_item(client, org, target["id"])
    assert item["approval"] is None and item["content"] == {"text": "Staff changed the item"}

    # A hash that is not the proposal's is refused as well, with nothing approved.
    other = await propose_new_post(rt, campaign, rt.clock.now() + timedelta(hours=6))
    form = await read_form(
        urls.proposals(campaign["id"]), urls.proposal_accept(campaign["id"], other["id"])
    )
    since = len(api_calls)
    refused = await send_form(form, {"proposed_content_hash": "0" * 64})
    assert refused.status_code == 409
    assert json.loads(
        reach.check(urls.PROPOSAL_ACCEPT, since, proposal_id=other["id"]).content
    ) == {"content_hash": "0" * 64}
    assert await _approvals(rt) == approvals_before


# --- Host stand-in ----------------------------------------------------------------------------


async def test_the_stand_in_forms_send_signed_calls_that_the_api_accepts(
    console: httpx.AsyncClient,
    submit: Any,
    reach: Reach,
    api_calls: ApiCalls,
    client: httpx.AsyncClient,
    org: Org,
    campaign: dict[str, Any],
    clock: FakeClock,
) -> None:
    page = urls.standin(campaign["id"])
    since = len(api_calls)
    assert (await console.get(page)).status_code == 200
    reach.check_read(urls.STANDIN, since, campaign_id=campaign["id"])

    clock.advance(timedelta(minutes=5))
    since = len(api_calls)
    sold = await submit(
        page, urls.standin_sales(campaign["id"]), {"tickets_sold": "30", "capacity": "100"}
    )
    # The api accepted the signature: the answer is the redirect, not an error page.
    assert sold.status_code == 303, sold.text
    request = reach.check(urls.STANDIN_SALES, since, host_event_ref=REF)
    assert json.loads(request.content)["as_of"] == clock.now().isoformat().replace("+00:00", "Z")

    sent: list[dict[str, Any]] = []
    for form_values in ({"venue": "The Hall"}, {"type": "sold_out"}, {"type": "cancelled"}):
        since = len(api_calls)
        done = await submit(page, urls.standin_event_change(campaign["id"]), form_values)
        assert done.status_code == 303, done.text
        request = reach.check(urls.STANDIN_EVENT_CHANGE, since, host_event_ref=REF)
        sent.append(json.loads(request.content))
    assert [change["type"] for change in sent] == ["updated", "sold_out", "cancelled"]
    assert len({change["delivery_id"] for change in sent}) == 3
    assert sent[0]["event"]["host_event_ref"] == REF and sent[0]["event"]["venue"] == "The Hall"
    assert all("event" not in change for change in sent[1:])

    # The effect, in the api: the event is cancelled.
    campaign_now = (await client.get(f"/v1/campaigns/{campaign['id']}", headers=org.headers)).json()
    assert campaign_now["event_status"] == "cancelled"


async def test_a_stand_in_call_without_a_valid_signature_is_refused_by_the_api(
    console: httpx.AsyncClient,
    campaign: dict[str, Any],
    clock: FakeClock,
    org: Org,
    client: httpx.AsyncClient,
) -> None:
    """The control for the signature check above: the api does verify what the console sends."""
    body = json.dumps({"delivery_id": "d-1", "type": "cancelled"}).encode()
    response = await client.post(
        f"/v1/events/{REF}/changes",
        content=body,
        headers={
            "Authorization": f"Bearer {org.api_key}",
            "Content-Type": "application/json",
            signing.SIGNATURE_HEADER: signing.sign("not-the-secret-0123456789", body, clock.now()),
        },
    )
    assert response.status_code == 401
    assert (await approve(client, org, find_item(campaign, "landing")))["status"] != "cancelled"
