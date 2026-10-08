"""The host stand-in pages: the event change form and the sales snapshot form
(architecture §20.4; FR-6, FR-15, FR-22). The forms send signed webhooks to the real api app, and
each test asserts the effect in the api."""

import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from promotor.config import Settings
from promotor.console import urls
from promotor.console.auth import FORM_TOKEN_FIELD
from promotor.console.settings import ConsoleSettings
from tests.agenting import agent_on
from tests.console.conftest import ApiCalls
from tests.fakes.clock import FakeClock
from tests.helpers import Org, approve, find_item, get_item
from tests.scheduling import fake_only


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return agent_on(fake_only(settings))


def _page_url(campaign: dict[str, Any]) -> str:
    return urls.standin(campaign["id"])


def _event_change(campaign: dict[str, Any]) -> str:
    return urls.standin_event_change(campaign["id"])


async def test_the_page_marks_both_forms_as_test_tools_and_shows_the_current_event(
    console: httpx.AsyncClient, campaign: dict[str, Any], read_form: Any
) -> None:
    page = await console.get(_page_url(campaign))
    assert page.status_code == 200
    assert page.text.count("stands in for the ticket system") == 2
    form = await read_form(page, _event_change(campaign))
    event = campaign["event"]
    assert form.fields["title"] == event["title"] == "Midsummer Jazz Night"
    assert form.fields["description"] == event["description"]
    assert form.fields["eventDate"] == event["eventDate"]
    assert form.fields["venue"] == "The Courtyard" and form.fields["price"] == "€12"
    assert form.fields["ticketUrl"] == event["ticketUrl"] == "https://host.test/tickets/evt-1001"
    sales = await read_form(page, urls.standin_sales(campaign["id"]))
    assert {"tickets_sold", "capacity"} <= set(sales.fields)


async def test_an_updated_event_sets_the_dependent_items_to_needs_reapproval(
    console: httpx.AsyncClient,
    submit: Any,
    org: Org,
    client: httpx.AsyncClient,
    campaign: dict[str, Any],
    api_calls: ApiCalls,
) -> None:
    approved = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    done = await submit(_page_url(campaign), _event_change(campaign), {"venue": "The Hall"})
    assert done.status_code == 303, done.text
    assert api_calls.lines()[-1] == "POST /v1/events/evt-1001/changes"

    body = json.loads(api_calls.last.content)
    assert body["type"] == "updated" and body["delivery_id"]
    # The complete event, with the same `host_event_ref`, and the one field that changed.
    assert body["event"]["host_event_ref"] == "evt-1001"
    assert body["event"]["venue"] == "The Hall"
    assert body["event"]["title"] == "Midsummer Jazz Night"
    assert body["event"]["eventDate"] == "2026-12-01T19:30:00+01:00"

    assert (await get_item(client, org, approved["id"]))["status"] == "needs_reapproval"
    page = await console.get(done.headers["location"])
    assert "Event change updated: accepted." in page.text and "facts version 2" in page.text
    assert 'value="The Hall"' in page.text


async def test_each_submission_has_a_new_delivery_id(
    submit: Any, campaign: dict[str, Any], api_calls: ApiCalls
) -> None:
    ids = []
    for venue in ("Hall A", "Hall B"):
        await submit(_page_url(campaign), _event_change(campaign), {"venue": venue})
        ids.append(json.loads(api_calls.last.content)["delivery_id"])
    assert len(set(ids)) == 2


async def test_a_cancelled_event_cancels_the_pending_items(
    console: httpx.AsyncClient,
    submit: Any,
    org: Org,
    client: httpx.AsyncClient,
    campaign: dict[str, Any],
    api_calls: ApiCalls,
) -> None:
    approved = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    done = await submit(_page_url(campaign), _event_change(campaign), {"type": "cancelled"})
    assert done.status_code == 303
    # Only a `cancelled` change, with no event.
    assert set(json.loads(api_calls.last.content)) == {"delivery_id", "type"}
    assert (await get_item(client, org, approved["id"]))["status"] == "cancelled"
    assert (await get_item(client, org, find_item(campaign, "landing")["id"]))["status"] == (
        "cancelled"
    )
    page = await console.get(done.headers["location"])
    assert "The event is cancelled" in page.text


async def test_a_sold_out_event_pauses_the_pending_items(
    submit: Any,
    org: Org,
    client: httpx.AsyncClient,
    campaign: dict[str, Any],
) -> None:
    approved = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    done = await submit(_page_url(campaign), _event_change(campaign), {"type": "sold_out"})
    assert done.status_code == 303
    assert (await get_item(client, org, approved["id"]))["status"] == "paused"


async def test_an_event_that_the_api_refuses_shows_its_code_and_keeps_the_typed_values(
    build_console: Any,
    console_client: Any,
    console_settings: ConsoleSettings,
    sign_in: Any,
    read_form: Any,
    send_form: Any,
    campaign: dict[str, Any],
) -> None:
    # A console that signs with a secret that the api does not know: the api refuses the webhook.
    settings = console_settings.model_copy(
        update={"inbound_webhook_secret": SecretStr("a-wrong-inbound-secret-0123456789abcdef")}
    )
    client = console_client(build_console(settings))
    assert (await sign_in(client)).status_code == 303
    form = await read_form(_page_url(campaign), _event_change(campaign), client=client)
    refused = await send_form(form, {"venue": "Typed hall"}, client=client)
    assert refused.status_code == 502
    assert 'data-error-status="401"' in refused.text
    assert 'value="Typed hall"' in refused.text
    assert "a-wrong-inbound-secret" not in refused.text


async def test_an_event_date_without_an_offset_is_refused_before_the_api_is_called(
    submit: Any, campaign: dict[str, Any], api_calls: ApiCalls
) -> None:
    before = len(api_calls)
    refused = await submit(
        _page_url(campaign), _event_change(campaign), {"eventDate": "2026-12-01T19:30:00"}
    )
    assert refused.status_code == 400
    assert 'data-error-code="validation_error"' in refused.text
    assert "eventDate" in refused.text
    # The typed value is put back in the form, and no webhook was sent.
    assert 'value="2026-12-01T19:30:00"' in refused.text
    assert [line for line in api_calls.lines()[before:] if "POST" in line] == []


async def test_an_updated_event_needs_a_title(
    submit: Any, campaign: dict[str, Any], api_calls: ApiCalls
) -> None:
    refused = await submit(_page_url(campaign), _event_change(campaign), {"title": ""})
    assert refused.status_code == 400
    assert 'data-error-code="validation_error"' in refused.text


async def test_a_sales_snapshot_is_sent_with_the_clocks_time(
    console: httpx.AsyncClient,
    submit: Any,
    campaign: dict[str, Any],
    clock: FakeClock,
    api_calls: ApiCalls,
) -> None:
    clock.advance(timedelta(hours=3))
    done = await submit(
        _page_url(campaign),
        urls.standin_sales(campaign["id"]),
        {"tickets_sold": "20", "capacity": "100"},
    )
    assert done.status_code == 303, done.text
    assert api_calls.lines()[-1] == "POST /v1/events/evt-1001/sales"
    assert json.loads(api_calls.last.content) == {
        "tickets_sold": 20,
        "capacity": 100,
        "as_of": clock.now().isoformat().replace("+00:00", "Z"),
    }
    page = await console.get(done.headers["location"])
    assert "Sales snapshot sent: 20 of 100 tickets sold." in page.text


@pytest.mark.parametrize(
    ("values", "code"),
    [
        ({"tickets_sold": "120", "capacity": "100"}, "validation_error"),
        ({"tickets_sold": "-1", "capacity": "100"}, "validation_error"),
        ({"tickets_sold": "many", "capacity": "100"}, "validation_error"),
        ({"tickets_sold": "5", "capacity": "0"}, "validation_error"),
    ],
)
async def test_a_sales_snapshot_that_is_not_valid_is_refused_and_not_sent(
    submit: Any,
    campaign: dict[str, Any],
    api_calls: ApiCalls,
    values: dict[str, str],
    code: str,
) -> None:
    before = len(api_calls)
    refused = await submit(_page_url(campaign), urls.standin_sales(campaign["id"]), values)
    assert refused.status_code == 400
    assert f'data-error-code="{code}"' in refused.text
    assert [line for line in api_calls.lines()[before:] if "POST" in line] == []


async def test_the_forms_need_a_known_campaign(console: httpx.AsyncClient, form_token: Any) -> None:
    missing = "00000000-0000-0000-0000-000000000000"
    page = await console.get(urls.standin(missing))
    assert page.status_code == 404
    sent = await console.post(
        urls.standin_sales(missing),
        data={FORM_TOKEN_FIELD: form_token(console), "tickets_sold": "1", "capacity": "2"},
    )
    assert sent.status_code == 404
