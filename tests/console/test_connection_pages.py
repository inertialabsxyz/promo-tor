"""The connection pages: status, connect email, connect X or Instagram, disconnect
(architecture §20.3; FR-7, FR-20; EV-9). The pages run against the real api app."""

import io
from typing import Any

import httpx
import pytest

from promotor.config import Settings
from promotor.console import urls
from promotor.console.auth import FORM_TOKEN_FIELD
from promotor.runtime import Runtime
from tests.console.conftest import ApiCalls
from tests.emailing import API_KEY, FROM_ADDRESS, list_connections
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.promokit import FakePromoKit
from tests.fakes.x import FakeX
from tests.helpers import Org
from tests.xposting import callback, state_of, x_settings, x_transport

# A key with a space in it: the api refuses it with a `400` and stores nothing.
REFUSED_KEY = "re_test_Zk3vQ9pLm2Xa 7Tn4Rb8Wc1Yd"


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return x_settings(settings)


@pytest.fixture
def x(clock: FakeClock) -> FakeX:
    return FakeX(clock)


@pytest.fixture
def transport(promokit: FakePromoKit, host: FakeHost, x: FakeX) -> httpx.MockTransport:
    return x_transport(promokit, host, x)


async def test_the_page_lists_each_channel_as_not_connected_at_first(
    console: httpx.AsyncClient,
) -> None:
    page = await console.get(urls.CONNECTIONS)
    assert page.status_code == 200
    for channel in ("email", "x", "instagram"):
        assert f'id="channel-{channel}"' in page.text
    assert page.text.count('data-status="not connected"') == 3
    # No disconnect form for a channel that is not connected.
    assert "/disconnect" not in page.text


async def test_connecting_email_shows_the_status_and_the_from_address_but_never_the_key(
    console: httpx.AsyncClient,
    submit: Any,
    org: Org,
    client: httpx.AsyncClient,
    api_calls: ApiCalls,
) -> None:
    sent = await submit(
        urls.CONNECTIONS,
        urls.CONNECTION_EMAIL,
        {"api_key": API_KEY, "from_address": FROM_ADDRESS},
    )
    assert sent.status_code == 303
    assert sent.headers["location"].startswith(urls.CONNECTIONS)
    assert api_calls.lines()[-1] == "PUT /v1/connections/email"

    page = await console.get(sent.headers["location"])
    assert page.status_code == 200
    assert "Email is connected." in page.text
    assert 'data-status="connected"' in page.text
    assert "news@centre.test" in page.text
    assert API_KEY not in page.text
    assert [c["channel"] for c in await list_connections(client, org)] == ["email"]
    # A connected channel can be disconnected, and replaced.
    assert urls.connection_disconnect("email") in page.text


async def test_a_refused_email_connection_shows_the_error_and_keeps_no_key_in_the_form(
    console: httpx.AsyncClient, submit: Any, org: Org, client: httpx.AsyncClient
) -> None:
    refused = await submit(
        urls.CONNECTIONS,
        urls.CONNECTION_EMAIL,
        {"api_key": REFUSED_KEY, "from_address": FROM_ADDRESS},
    )
    assert refused.status_code == 400
    assert 'data-error-code="validation_error"' in refused.text
    assert "api_key" in refused.text  # the field that the api names
    # The from-address is put back in the form; the key is not, and is nowhere in the page.
    assert "news@centre.test" in refused.text
    assert "7Tn4Rb8Wc1Yd" not in refused.text and "re_test_Zk3vQ9pLm2Xa" not in refused.text
    assert await list_connections(client, org) == []


async def test_the_resend_key_is_in_no_page_no_response_and_no_log_line(
    console: httpx.AsyncClient,
    submit: Any,
    console_logs: io.StringIO,
    api_calls: ApiCalls,
) -> None:
    """EV-9: after a successful connect and after a failed one."""
    responses: list[httpx.Response] = []
    for key, address in ((API_KEY, FROM_ADDRESS), (REFUSED_KEY, FROM_ADDRESS), (API_KEY, "x")):
        responses.append(
            await submit(
                urls.CONNECTIONS, urls.CONNECTION_EMAIL, {"api_key": key, "from_address": address}
            )
        )
        responses.append(await console.get(urls.CONNECTIONS))
    # The first connect worked, the second and the third were refused.
    assert [r.status_code for r in responses[::2]] == [303, 400, 400]
    # The key did reach the api: the checks below read something.
    assert any(API_KEY.encode() in request.content for request in api_calls.requests)

    secrets = [API_KEY, REFUSED_KEY, "7Tn4Rb8Wc1Yd", "Zk3vQ9pLm2Xa"]
    seen = (
        "\n".join(f"{r.status_code}\n{r.headers}\n{r.text}\n{r.url}" for r in responses)
        + console_logs.getvalue()
    )
    assert "api call" in console_logs.getvalue()
    for secret in secrets:
        assert secret not in seen


async def test_connecting_x_sends_the_browser_to_the_platform_and_the_callback_to_the_api(
    console: httpx.AsyncClient,
    submit: Any,
    client: httpx.AsyncClient,
    x: FakeX,
    api_calls: ApiCalls,
) -> None:
    page = await console.get(urls.CONNECTIONS)
    # The page says where the tester goes, and that they come back to load it again.
    assert "load this page again" in page.text

    started = await submit(urls.CONNECTIONS, urls.connection_oauth_start("x"))
    assert started.status_code == 303
    location = started.headers["location"]
    assert location.startswith("https://x.com/i/oauth2/authorize?")
    assert api_calls.lines()[-1] == "POST /v1/connections/x/oauth/start"
    # The platform's redirect address is the api's callback, not a console page.
    assert httpx.URL(location).params["redirect_uri"].endswith("/v1/connections/x/oauth/callback")

    # The tester grants access at X; X sends the browser to the api. The console is not involved.
    response = await callback(client, state_of(location), x.authorize(location))
    assert response.status_code == 200, response.text

    again = await console.get(urls.CONNECTIONS)
    assert 'id="channel-x"' in again.text and 'data-status="connected"' in again.text


async def test_a_refused_oauth_start_shows_the_error_and_goes_nowhere(
    console: httpx.AsyncClient, submit: Any, rt: Runtime
) -> None:
    rt.settings = rt.settings.model_copy(update={"x_client_id": None})
    refused = await submit(urls.CONNECTIONS, urls.connection_oauth_start("x"))
    assert refused.status_code == 409
    assert "location" not in refused.headers
    assert 'data-error-code="oauth_not_configured"' in refused.text


async def test_oauth_has_no_start_for_email(console: httpx.AsyncClient, form_token: Any) -> None:
    response = await console.post(
        urls.connection_oauth_start("email"), data={FORM_TOKEN_FIELD: form_token(console)}
    )
    assert response.status_code == 400


async def test_disconnecting_removes_the_connection(
    console: httpx.AsyncClient,
    submit: Any,
    org: Org,
    client: httpx.AsyncClient,
    api_calls: ApiCalls,
) -> None:
    await submit(
        urls.CONNECTIONS,
        urls.CONNECTION_EMAIL,
        {"api_key": API_KEY, "from_address": FROM_ADDRESS},
    )
    done = await submit(urls.CONNECTIONS, urls.connection_disconnect("email"))
    assert done.status_code == 303
    assert api_calls.lines()[-1] == "DELETE /v1/connections/email"
    assert await list_connections(client, org) == []
    page = await console.get(done.headers["location"])
    assert "Email is disconnected." in page.text
    assert page.text.count('data-status="not connected"') == 3


async def test_disconnecting_a_channel_that_is_not_connected_shows_the_refusal(
    console: httpx.AsyncClient, form_token: Any
) -> None:
    response = await console.post(
        urls.connection_disconnect("x"), data={FORM_TOKEN_FIELD: form_token(console)}
    )
    assert response.status_code == 404
    assert 'data-error-status="404"' in response.text
