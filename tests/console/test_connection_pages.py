"""The connection pages: status, connect email, connect X or Instagram, disconnect
(architecture §20.3; FR-7, FR-20; EV-9). The pages run against the real api app.

After the consent of X or Instagram, the api sends the browser back to the connections page with
the result, and the page says what occurred in words for people (inertialabsxyz/promo-tor#61).
"""

import io
from typing import Any

import httpx
import pytest

from promotor.config import Settings
from promotor.console import urls
from promotor.console.auth import FORM_TOKEN_FIELD
from promotor.console.settings import ConsoleSettings
from promotor.runtime import Runtime
from tests.console.conftest import CONSOLE_URL, ApiCalls, BuildConsole, ConsoleClient, SignIn
from tests.emailing import API_KEY, FROM_ADDRESS, list_connections
from tests.fakes import instagram as fake_instagram
from tests.fakes import x as fake_x
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.instagram import FakeInstagram
from tests.fakes.promokit import FakePromoKit
from tests.fakes.x import FakeX
from tests.helpers import Org
from tests.instagramming import instagram_settings
from tests.xposting import callback, state_of, x_settings

# A key with a space in it: the api refuses it with a `400` and stores nothing.
REFUSED_KEY = "re_test_Zk3vQ9pLm2Xa 7Tn4Rb8Wc1Yd"


@pytest.fixture
def settings(settings: Settings) -> Settings:
    both = instagram_settings(x_settings(settings))
    # The console's connections page is a permitted return address (architecture §13).
    return both.model_copy(update={"oauth_return_origins": [CONSOLE_URL]})


@pytest.fixture
def x(clock: FakeClock) -> FakeX:
    return FakeX(clock)


@pytest.fixture
def instagram(clock: FakeClock) -> FakeInstagram:
    return FakeInstagram(clock)


@pytest.fixture
def transport(
    promokit: FakePromoKit, host: FakeHost, x: FakeX, instagram: FakeInstagram
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "promokit.test":
            return promokit.handle(request)
        if request.url.host == "host.test":
            return host.handle(request)
        if request.url.host == fake_x.API_HOST:
            return x.handle(request)
        if request.url.host in fake_instagram.HOSTS:
            return instagram.handle(request)
        raise AssertionError(f"unexpected outbound request to {request.url}")

    return httpx.MockTransport(handler)


async def _consent(
    console: httpx.AsyncClient,
    submit: Any,
    client: httpx.AsyncClient,
    channel: str,
    authorize: Any,
) -> httpx.Response:
    """The tester starts the connection in the console, gives access at the platform, and the
    platform sends the browser to the api's callback. Returns the callback's answer."""
    started = await submit(urls.CONNECTIONS, urls.connection_oauth_start(channel))
    assert started.status_code == 303, started.text
    location = started.headers["location"]
    return await callback(client, state_of(location), authorize(location), channel)


def _back(response: httpx.Response) -> str:
    """The console page that the api sent the browser back to."""
    assert response.status_code == 303, response.text
    location = response.headers["location"]
    assert location.startswith(CONSOLE_URL + urls.CONNECTIONS + "?")
    return location.removeprefix(CONSOLE_URL)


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


async def test_connecting_x_comes_back_to_the_page_with_the_connected_account(
    console: httpx.AsyncClient,
    submit: Any,
    client: httpx.AsyncClient,
    x: FakeX,
    api_calls: ApiCalls,
) -> None:
    page = await console.get(urls.CONNECTIONS)
    # The page says where the browser goes, and that it comes back here.
    assert "comes back to this page" in page.text

    started = await submit(urls.CONNECTIONS, urls.connection_oauth_start("x"))
    assert started.status_code == 303
    location = started.headers["location"]
    assert location.startswith("https://x.com/i/oauth2/authorize?")
    assert api_calls.lines()[-1] == "POST /v1/connections/x/oauth/start"
    # The platform's redirect address is the api's callback, not a console page.
    assert httpx.URL(location).params["redirect_uri"].endswith("/v1/connections/x/oauth/callback")

    # The tester gives access at X; X sends the browser to the api, and the api back here.
    response = await callback(client, state_of(location), x.authorize(location))
    back = _back(response)
    assert httpx.URL(back).params["result"] == "connected"

    again = await console.get(back)
    assert again.status_code == 200
    assert 'id="connection-result"' in again.text and 'data-result="connected"' in again.text
    assert "X is connected." in again.text
    assert 'id="channel-x"' in again.text and 'data-status="connected"' in again.text
    assert "thecentre" in again.text  # the username of `fixtures/x/me.json`


async def test_connecting_instagram_shows_the_account_name_and_the_expiry(
    console: httpx.AsyncClient,
    submit: Any,
    client: httpx.AsyncClient,
    instagram: FakeInstagram,
    clock: FakeClock,
) -> None:
    """The success path of the issue's second report: the browser is on "Connections", and the
    page shows the channel, the status, the account name and the expiry date."""
    response = await _consent(console, submit, client, "instagram", instagram.authorize)

    page = await console.get(_back(response))

    assert page.status_code == 200
    result = page.text[page.text.index('id="connection-result"') :]
    result = result[: result.index("</div>")]
    assert "Instagram is connected." in result
    assert 'data-status="connected"' in result
    assert instagram.account["username"] in result
    assert "Expires" in result and "<time" in result


async def test_a_personal_instagram_account_says_how_to_make_it_professional(
    console: httpx.AsyncClient,
    submit: Any,
    client: httpx.AsyncClient,
    instagram: FakeInstagram,
) -> None:
    instagram.account["account_type"] = "Personal"
    response = await _consent(console, submit, client, "instagram", instagram.authorize)

    page = await console.get(_back(response))

    assert page.status_code == 200
    assert 'data-result="instagram_account_not_professional"' in page.text
    assert "Instagram is not connected." in page.text
    assert "Business or Creator account" in page.text
    assert "Settings → Account type and tools → Switch to professional account" in page.text
    assert "Then connect Instagram again." in page.text
    assert page.text.count('data-status="not connected"') == 3


async def test_a_consent_that_was_not_given_says_to_connect_again(
    console: httpx.AsyncClient, submit: Any, client: httpx.AsyncClient
) -> None:
    started = await submit(urls.CONNECTIONS, urls.connection_oauth_start("x"))
    location = started.headers["location"]
    response = await client.get(
        "/v1/connections/x/oauth/callback",
        params={"state": state_of(location), "error": "access_denied"},
    )

    page = await console.get(_back(response))

    assert 'data-result="oauth_consent_denied"' in page.text
    assert "Access was not given on X." in page.text
    assert "Connect X again." in page.text


@pytest.mark.parametrize(
    ("query", "shown"),
    [
        ({"channel": "x", "result": "something_new"}, "something_new"),
        ({"channel": "x", "result": "<b>bad</b>"}, "unknown"),
    ],
)
async def test_a_result_the_console_does_not_know_is_shown_with_its_code(
    console: httpx.AsyncClient, query: dict[str, str], shown: str
) -> None:
    page = await console.get(urls.CONNECTIONS, params=query)
    assert page.status_code == 200
    assert f'data-result="{shown}"' in page.text
    assert "The connection did not complete." in page.text
    assert "<b>bad</b>" not in page.text


@pytest.mark.parametrize(
    "query", [{"result": "connected"}, {"channel": "email", "result": "connected"}, {}]
)
async def test_no_result_is_shown_without_a_channel_of_oauth(
    console: httpx.AsyncClient, query: dict[str, str]
) -> None:
    page = await console.get(urls.CONNECTIONS, params=query)
    assert 'id="connection-result"' not in page.text


async def test_the_return_address_uses_the_public_address_of_the_console(
    build_console: BuildConsole,
    console_settings: ConsoleSettings,
    console_client: ConsoleClient,
    sign_in: SignIn,
    submit: Any,
    api_calls: ApiCalls,
) -> None:
    """Behind a proxy, the console does not know its public address from the request."""
    public = console_settings.model_copy(update={"public_base_url": "https://console.example/"})
    console = console_client(build_console(public))
    await sign_in(console)

    started = await submit(urls.CONNECTIONS, urls.connection_oauth_start("x"), client=console)

    # The api refuses the address: its origin is not one that the api permits.
    assert started.status_code == 400
    assert 'data-error-code="oauth_return_url_not_allowed"' in started.text
    [request] = [r for r in api_calls.requests if r.url.path.endswith("/oauth/start")]
    assert request.content == b'{"return_url": "https://console.example/connections"}'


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
