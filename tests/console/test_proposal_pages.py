"""The proposal pages: list, accept, reject (architecture §20.3; FR-17, FR-18, FR-20; EV-12,
EV-13). The pages run against the real api app, with proposals made without a model."""

import re
from datetime import timedelta
from typing import Any

import httpx
import pytest

from promotor.config import Settings
from promotor.console import urls
from promotor.runtime import Runtime
from promotor.schemas.enums import ProposalKind
from tests.agenting import agent_on, propose, propose_new_post
from tests.console.conftest import ApiCalls
from tests.fakes.clock import FakeClock
from tests.helpers import Org, find_item, get_item


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return agent_on(settings)


async def _campaign(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> dict[str, Any]:
    response = await client.get(f"/v1/campaigns/{campaign['id']}", headers=org.headers)
    body: dict[str, Any] = response.json()
    return body


async def test_a_campaign_with_no_proposals_says_so(
    console: httpx.AsyncClient, campaign: dict[str, Any]
) -> None:
    page = await console.get(urls.proposals(campaign["id"]))
    assert page.status_code == 200
    assert "This campaign has no suggestions." in page.text
    # The page is in the area "Suggestions" of the shell, and it links to its campaign.
    current = f'<a href="{urls.proposals(campaign["id"])}" aria-current="page">Suggestions</a>'
    assert current in page.text
    assert f'href="{urls.campaign(campaign["id"])}"' in page.text
    # The host stand-in is a test tool: it is not in the navigation.
    assert urls.standin(campaign["id"]) not in page.text


async def test_an_open_proposal_shows_what_it_changes_why_and_the_evidence(
    console: httpx.AsyncClient,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    read_form: Any,
) -> None:
    proposal = await propose_new_post(
        rt, campaign, clock.now() + timedelta(hours=6), "Half the seats are gone <b>now</b>"
    )
    page = await console.get(urls.proposals(campaign["id"]))
    assert page.status_code == 200
    assert "<h2>New post: X</h2>" in page.text
    assert '<span class="status warn" data-status="open">Needs your decision</span>' in page.text
    # The navigation shows how many suggestions are open.
    assert 'Suggestions <span class="count">1<span class="sr"> open</span></span></a>' in page.text
    assert "Sales are slow for the time left." in page.text
    # The dates are dates for people: no ISO timestamp is on the page outside the technical
    # details and the attributes of the `time` elements.
    assert "Suggested on <time" in page.text and "Friday 2 October 2026, 11:00</time>" in page.text
    assert (
        "New time</dt><dd><time" in page.text and "Friday 2 October 2026, 17:00</time>" in page.text
    )
    readable = re.sub(r'<details class="tech">.*?</section>', "", page.text, flags=re.DOTALL)
    assert not re.search(r">[^<]*\d{4}-\d{2}-\d{2}T", readable)
    # The content hash, the raw JSON and the evidence are in the technical details.
    technical = page.text[page.text.index('<details class="tech">') :]
    assert "<summary>Technical details</summary>" in technical
    assert "tickets_sold" in technical and "tickets_sold" not in readable
    assert proposal["proposed_content_hash"] in technical
    assert f"<code>{proposal['proposed_content_hash']}</code>" not in readable
    assert "2026-10-02T15:00:00+00:00" in technical
    # The new text is shown as text for a person, and escaped.
    assert 'class="content-text">Half the seats are gone &lt;b&gt;now&lt;/b&gt;</dd>' in readable
    # Content is escaped (as JSON text, which writes `<` as `\u003c`): it can come from a model.
    assert "Half the seats are gone \\u003cb\\u003enow" in page.text
    assert "<b>now</b>" not in page.text
    # The accept form carries the hash that the page shows.
    accept = await read_form(page, urls.proposal_accept(campaign["id"], proposal["id"]))
    assert accept.fields["proposed_content_hash"] == proposal["proposed_content_hash"]
    assert proposal["proposed_content_hash"] in page.text
    await read_form(page, urls.proposal_reject(campaign["id"], proposal["id"]))


async def test_accepting_approves_the_proposal_and_shows_its_status(
    console: httpx.AsyncClient,
    submit: Any,
    rt: Runtime,
    org: Org,
    client: httpx.AsyncClient,
    campaign: dict[str, Any],
    clock: FakeClock,
    api_calls: ApiCalls,
) -> None:
    proposal = await propose_new_post(rt, campaign, clock.now() + timedelta(hours=6))
    done = await submit(
        urls.proposals(campaign["id"]), urls.proposal_accept(campaign["id"], proposal["id"])
    )
    assert done.status_code == 303
    assert api_calls.lines()[-1] == f"POST /v1/proposals/{proposal['id']}/accept"

    page = await console.get(done.headers["location"])
    assert "The suggestion is accepted." in page.text
    assert "Accepted by ana on <time" in page.text
    assert 'data-status="accepted"' in page.text and "ana" in page.text
    # A decided proposal has no accept or reject form.
    assert "/accept" not in page.text and "/reject" not in page.text
    after = await _campaign(client, org, campaign)
    added = [i for i in after["items"] if i["origin"] == "proposal"]
    assert len(added) == 1
    assert added[0]["approval"]["approved_by"] == "ana"
    assert added[0]["approval"]["content_hash"] == proposal["proposed_content_hash"]


async def test_accepting_a_proposal_that_has_no_content_sends_no_hash(
    console: httpx.AsyncClient,
    submit: Any,
    rt: Runtime,
    org: Org,
    client: httpx.AsyncClient,
    campaign: dict[str, Any],
    clock: FakeClock,
    api_calls: ApiCalls,
) -> None:
    target = find_item(campaign, "social", "x", "mid")
    slot = clock.now() + timedelta(hours=6)
    proposal = await propose(
        rt,
        campaign,
        kind=ProposalKind.RESCHEDULE,
        target_item_id=target["id"],
        proposed_scheduled_at=slot,
    )
    page = await console.get(urls.proposals(campaign["id"]))
    assert "proposed_content_hash" not in page.text
    done = await submit(page, urls.proposal_accept(campaign["id"], proposal["id"]))
    assert done.status_code == 303, done.text
    assert api_calls.last.content == b"{}"
    assert (await get_item(client, org, target["id"]))["scheduled_at"] is not None


async def test_rejecting_stores_the_reason_and_shows_it(
    console: httpx.AsyncClient,
    submit: Any,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    api_calls: ApiCalls,
) -> None:
    proposal = await propose_new_post(rt, campaign, clock.now() + timedelta(hours=6))
    done = await submit(
        urls.proposals(campaign["id"]),
        urls.proposal_reject(campaign["id"], proposal["id"]),
        {"reason": "We do not discount."},
    )
    assert done.status_code == 303
    assert api_calls.lines()[-1] == f"POST /v1/proposals/{proposal['id']}/reject"
    page = await console.get(done.headers["location"])
    assert "The suggestion is rejected." in page.text
    assert 'data-status="rejected"' in page.text and "We do not discount." in page.text


async def test_rejecting_without_a_reason_is_allowed(
    console: httpx.AsyncClient,
    submit: Any,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    api_calls: ApiCalls,
) -> None:
    proposal = await propose_new_post(rt, campaign, clock.now() + timedelta(hours=6))
    done = await submit(
        urls.proposals(campaign["id"]), urls.proposal_reject(campaign["id"], proposal["id"])
    )
    assert done.status_code == 303
    assert api_calls.last.content == b"{}"


async def test_a_proposal_that_is_not_open_cannot_be_decided_again(
    console: httpx.AsyncClient,
    send_form: Any,
    read_form: Any,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
) -> None:
    proposal = await propose_new_post(rt, campaign, clock.now() + timedelta(hours=6))
    path = urls.proposals(campaign["id"])
    accept = await read_form(path, urls.proposal_accept(campaign["id"], proposal["id"]))
    reject = await read_form(path, urls.proposal_reject(campaign["id"], proposal["id"]))
    assert (await send_form(reject)).status_code == 303
    again = await send_form(accept)
    assert again.status_code == 409
    assert 'data-error-code="proposal_not_open"' in again.text
    assert 'data-status="rejected"' in again.text


async def test_a_stale_proposal_is_refused_with_its_code_and_nothing_is_approved(
    console: httpx.AsyncClient,
    send_form: Any,
    read_form: Any,
    rt: Runtime,
    org: Org,
    client: httpx.AsyncClient,
    campaign: dict[str, Any],
) -> None:
    target = find_item(campaign, "social", "x", "mid")
    proposal = await propose(
        rt,
        campaign,
        kind=ProposalKind.REWRITE,
        target_item_id=target["id"],
        proposed_content={"text": "The agent's rewrite"},
    )
    # The tester loads the page, then staff edit the item: the proposal's base is gone (EV-13).
    form = await read_form(
        urls.proposals(campaign["id"]), urls.proposal_accept(campaign["id"], proposal["id"])
    )
    edited = await client.put(
        f"/v1/items/{target['id']}/content",
        json={"content": {"text": "Staff wrote this instead"}},
        headers=org.headers,
    )
    assert edited.status_code == 200, edited.text

    refused = await send_form(form)
    assert refused.status_code == 409
    assert 'data-error-code="proposal_stale"' in refused.text
    item = await get_item(client, org, target["id"])
    assert item["content"] == {"text": "Staff wrote this instead"}
    assert item["approval"] is None


async def test_the_console_sends_the_hash_that_the_page_showed_not_a_new_one(
    console: httpx.AsyncClient,
    send_form: Any,
    read_form: Any,
    rt: Runtime,
    org: Org,
    client: httpx.AsyncClient,
    campaign: dict[str, Any],
    clock: FakeClock,
    api_calls: ApiCalls,
) -> None:
    proposal = await propose_new_post(rt, campaign, clock.now() + timedelta(hours=6))
    form = await read_form(
        urls.proposals(campaign["id"]), urls.proposal_accept(campaign["id"], proposal["id"])
    )
    other = "0" * 64
    refused = await send_form(form, {"proposed_content_hash": other})
    assert refused.status_code == 409
    # The api call is the last POST: the page then reads the proposals again to show the error.
    post = [request for request in api_calls.requests if request.method == "POST"][-1]
    assert post.content == f'{{"content_hash": "{other}"}}'.encode()
    after = await _campaign(client, org, campaign)
    assert [i for i in after["items"] if i["origin"] == "proposal"] == []
