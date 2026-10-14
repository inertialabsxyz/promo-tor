"""After the consent, the browser goes back to the host with the result (FR-7, architecture §13;
inertialabsxyz/promo-tor#61).

The host gives a return address at the start. The callback sends the browser there with
`channel` and `result`, or, without a usable address, shows a short page for people. It never
answers JSON, and the address holds no token, code or state. X and Instagram are the fakes.
"""

from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select
from tests.fakes import instagram as fake_instagram
from tests.fakes import x as fake_x
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.instagram import FakeInstagram
from tests.fakes.promokit import FakePromoKit
from tests.fakes.x import FakeX
from tests.helpers import Org
from tests.instagramming import instagram_connection, instagram_settings
from tests.xposting import callback, result_of, start_oauth, state_of, x_connection, x_settings

from promotor.config import Settings
from promotor.connections import oauth
from promotor.db.models import OAuthState
from promotor.runtime import Runtime

ORIGIN = "https://tickets.example"
RETURN_URL = ORIGIN + "/admin/connections"


@pytest.fixture
def settings(settings: Settings) -> Settings:
    both = instagram_settings(x_settings(settings))
    return both.model_copy(update={"oauth_return_origins": [ORIGIN, "http://localhost:8080"]})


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


async def _started(
    client: httpx.AsyncClient, org: Org, channel: str = "x", return_url: str = RETURN_URL
) -> str:
    response = await start_oauth(client, org, channel, return_url)
    assert response.status_code == 200, response.text
    url: str = response.json()["authorization_url"]
    return url


async def _states(rt: Runtime) -> int:
    async with rt.sessionmaker() as session:
        return await session.scalar(select(func.count()).select_from(OAuthState)) or 0


def _returned(response: httpx.Response) -> dict[str, str]:
    """The query of the return address, after a check that it is the host's page."""
    assert response.status_code == 303, response.text
    location = httpx.URL(response.headers["location"])
    assert str(location.copy_with(query=None)) == RETURN_URL
    return dict(location.params)


def _no_secret_in(response: httpx.Response, *values: str) -> None:
    seen = f"{response.headers}\n{response.text}"
    for value in values:
        assert value not in seen


# --- The return address goes back with the result ----------------------------------------------


async def test_a_good_x_connection_goes_back_to_the_host_with_connected(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX
) -> None:
    url = await _started(client, org)
    code = x.authorize(url)

    response = await callback(client, state_of(url), code)

    assert _returned(response) == {"channel": "x", "result": "connected"}
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.text == ""
    assert await x_connection(rt, org) is not None
    # No token, no code and no state in the address or anywhere in the answer (EV-9).
    tokens = [call.body.get("access_token", "") for call in x.of(fake_x.TOKEN) if call.body]
    _no_secret_in(response, code, state_of(url), *filter(None, tokens))


async def test_a_good_instagram_connection_goes_back_to_the_host_with_connected(
    client: httpx.AsyncClient, org: Org, rt: Runtime, instagram: FakeInstagram
) -> None:
    url = await _started(client, org, "instagram")
    code = instagram.authorize(url)

    response = await callback(client, state_of(url), code, "instagram")

    assert _returned(response) == {"channel": "instagram", "result": "connected"}
    assert await instagram_connection(rt, org) is not None
    _no_secret_in(response, code, state_of(url), *instagram.issued_tokens)


async def test_a_personal_instagram_account_goes_back_with_its_result(
    client: httpx.AsyncClient, org: Org, rt: Runtime, instagram: FakeInstagram
) -> None:
    instagram.account["account_type"] = "Personal"
    url = await _started(client, org, "instagram")

    response = await callback(client, state_of(url), instagram.authorize(url), "instagram")

    assert _returned(response) == {
        "channel": "instagram",
        "result": "instagram_account_not_professional",
    }
    assert await instagram_connection(rt, org) is None


@pytest.mark.parametrize("channel", ["x", "instagram"])
async def test_a_consent_the_person_refused_goes_back_with_consent_denied(
    client: httpx.AsyncClient, org: Org, rt: Runtime, channel: str
) -> None:
    """The platform sends `error` and no `code` (Instagram adds `error_reason` and a text)."""
    url = await _started(client, org, channel)

    response = await client.get(
        f"/v1/connections/{channel}/oauth/callback",
        params={
            "state": state_of(url),
            "error": "access_denied",
            "error_reason": "user_denied",
            "error_description": "The user denied your request.",
        },
    )

    assert _returned(response) == {"channel": channel, "result": "oauth_consent_denied"}
    # The state is used up: the round trip cannot be finished later.
    assert await _states(rt) == 0


async def test_a_different_platform_error_goes_back_with_exchange_failed(
    client: httpx.AsyncClient, org: Org
) -> None:
    url = await _started(client, org)

    response = await client.get(
        "/v1/connections/x/oauth/callback",
        params={"state": state_of(url), "error": "invalid_scope"},
    )

    assert _returned(response) == {"channel": "x", "result": "oauth_exchange_failed"}


async def test_a_redirect_with_a_known_state_and_no_code_goes_back_with_exchange_failed(
    client: httpx.AsyncClient, org: Org
) -> None:
    url = await _started(client, org)
    response = await client.get("/v1/connections/x/oauth/callback", params={"state": state_of(url)})
    assert _returned(response) == {"channel": "x", "result": "oauth_exchange_failed"}


async def test_a_refused_code_goes_back_with_exchange_failed(
    client: httpx.AsyncClient, org: Org, rt: Runtime
) -> None:
    url = await _started(client, org)
    response = await callback(client, state_of(url), "a-code-x-never-issued")
    assert _returned(response) == {"channel": "x", "result": "oauth_exchange_failed"}
    assert await x_connection(rt, org) is None


async def test_a_platform_that_does_not_answer_goes_back_with_provider_unavailable(
    client: httpx.AsyncClient, org: Org, x: FakeX
) -> None:
    url = await _started(client, org)
    code = x.authorize(url)
    x.unreachable = True
    response = await callback(client, state_of(url), code)
    assert _returned(response) == {"channel": "x", "result": "oauth_provider_unavailable"}


async def test_settings_removed_after_the_start_go_back_with_not_configured(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX
) -> None:
    url = await _started(client, org)
    code = x.authorize(url)
    rt.settings = rt.settings.model_copy(update={"x_client_id": None})
    response = await callback(client, state_of(url), code)
    assert _returned(response) == {"channel": "x", "result": "oauth_not_configured"}


async def test_an_expired_state_goes_back_with_state_invalid(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, clock: FakeClock
) -> None:
    url = await _started(client, org)
    code = x.authorize(url)
    clock.advance(oauth.STATE_TTL_SECONDS)

    response = await callback(client, state_of(url), code)

    assert _returned(response) == {"channel": "x", "result": "oauth_state_invalid"}
    assert x.calls == []
    assert await x_connection(rt, org) is None


async def test_the_query_of_the_return_address_is_kept_and_its_result_replaced(
    client: httpx.AsyncClient, org: Org, x: FakeX
) -> None:
    url = await _started(client, org, return_url=RETURN_URL + "?tab=social&result=old&channel=y")

    response = await callback(client, state_of(url), x.authorize(url))

    location = httpx.URL(response.headers["location"])
    assert location.params.multi_items() == [
        ("tab", "social"),
        ("channel", "x"),
        ("result", "connected"),
    ]


# --- No usable return address: a page for people -----------------------------------------------


async def test_without_a_return_address_the_callback_shows_a_page_not_json(
    client: httpx.AsyncClient, org: Org, x: FakeX
) -> None:
    response = await start_oauth(client, org)
    url = response.json()["authorization_url"]
    code = x.authorize(url)

    page = await callback(client, state_of(url), code)

    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert "X is connected" in page.text
    assert result_of(page) == "connected"
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["referrer-policy"] == "no-referrer"
    policy = page.headers["content-security-policy"]
    assert "default-src 'none'" in policy and "form-action 'none'" in policy
    assert "<script" not in page.text and "<form" not in page.text and "href=" not in page.text
    _no_secret_in(page, code, state_of(url))


async def test_the_page_says_how_to_make_an_instagram_account_professional(
    client: httpx.AsyncClient, org: Org, instagram: FakeInstagram
) -> None:
    instagram.account["account_type"] = "Personal"
    response = await start_oauth(client, org, "instagram")
    url = response.json()["authorization_url"]

    page = await callback(client, state_of(url), instagram.authorize(url), "instagram")

    assert page.status_code == 400
    assert result_of(page) == "instagram_account_not_professional"
    assert "Instagram is not connected" in page.text
    assert "Business or Creator account" in page.text
    assert "Settings → Account type and tools → Switch to professional account" in page.text
    assert "Instagram gave the account type <code>Personal</code>." in page.text


async def test_an_unknown_state_shows_the_page_even_with_a_return_address(
    client: httpx.AsyncClient, org: Org, rt: Runtime
) -> None:
    """Only a state promo-tor knows has a return address that it can trust."""
    await _started(client, org)
    page = await callback(client, "not-a-state-promo-tor-issued", "a-code")
    assert page.status_code == 400
    assert result_of(page) == "oauth_state_invalid"
    assert "location" not in page.headers


async def test_a_used_state_shows_the_page(client: httpx.AsyncClient, org: Org, x: FakeX) -> None:
    url = await _started(client, org)
    first = await callback(client, state_of(url), x.authorize(url))
    assert _returned(first)["result"] == "connected"

    again = await callback(client, state_of(url), x.authorize(url))

    assert again.status_code == 400
    assert result_of(again) == "oauth_state_invalid"


async def test_an_origin_that_is_not_permitted_any_more_gets_the_page(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX
) -> None:
    url = await _started(client, org)
    rt.settings = rt.settings.model_copy(update={"oauth_return_origins": []})

    page = await callback(client, state_of(url), x.authorize(url))

    assert page.status_code == 200
    assert result_of(page) == "connected"
    assert "location" not in page.headers


async def test_an_over_long_state_is_not_looked_up(client: httpx.AsyncClient) -> None:
    page = await callback(client, "s" * (oauth.MAX_STATE_LENGTH + 1), "a-code")
    assert page.status_code == 400
    assert result_of(page) == "oauth_state_invalid"


# --- The start refuses an address that is not permitted ----------------------------------------


@pytest.mark.parametrize(
    "return_url",
    [
        "https://evil.example/connections",
        "https://tickets.example.evil.example/",
        "http://tickets.example/admin",  # a different scheme is a different origin
        "https://tickets.example:8443/admin",  # and so is a different port
        "https://user@tickets.example/admin",
        "https://tickets.example\\@evil.example/",
        "https://tickets.example/admin#part",
        "https://tickets.example/ admin",
        "javascript:alert(1)",
        "//tickets.example/admin",
        "/admin/connections",
        "https://tickets.example/" + "a" * 2048,
    ],
)
async def test_a_return_address_on_an_origin_that_is_not_permitted_is_refused(
    client: httpx.AsyncClient, org: Org, rt: Runtime, return_url: str
) -> None:
    response = await start_oauth(client, org, "x", return_url)

    assert response.status_code == 400
    assert response.json()["error"] in ("oauth_return_url_not_allowed", "validation_error")
    # The refusal does not repeat the address, and no round trip was begun.
    assert "evil" not in response.text
    assert await _states(rt) == 0


async def test_no_return_address_is_permitted_when_no_origin_is_set(
    client: httpx.AsyncClient, org: Org, rt: Runtime
) -> None:
    rt.settings = rt.settings.model_copy(update={"oauth_return_origins": []})
    response = await start_oauth(client, org, "x", RETURN_URL)
    assert response.status_code == 400
    assert response.json()["error"] == "oauth_return_url_not_allowed"


@pytest.mark.parametrize(
    "return_url",
    [RETURN_URL, "HTTPS://Tickets.Example/admin?x=1", "http://localhost:8080/connections"],
)
async def test_a_return_address_on_a_permitted_origin_is_stored_with_the_state(
    client: httpx.AsyncClient, org: Org, rt: Runtime, return_url: str
) -> None:
    await _started(client, org, return_url=return_url)
    async with rt.sessionmaker() as session:
        stored = await session.scalar(select(OAuthState))
    assert stored is not None and stored.return_url == return_url


async def test_the_start_body_forbids_unknown_fields(client: httpx.AsyncClient, org: Org) -> None:
    response = await client.post(
        "/v1/connections/x/oauth/start", headers=org.headers, json={"return": RETURN_URL}
    )
    assert response.status_code == 400
    assert response.json()["error"] == "validation_error"


async def test_the_state_of_another_channel_goes_back_to_its_own_address(
    client: httpx.AsyncClient, org: Org, rt: Runtime
) -> None:
    """A state that promo-tor issued for Instagram, used on the X callback, is refused; the
    browser goes back to the address the host gave at that start."""
    async with rt.sessionmaker() as session:
        session.add(
            OAuthState(
                state="an-instagram-state-0123456789abcdef",
                organisation_id=org.id,
                channel="instagram",
                verifier_enc=None,
                return_url=RETURN_URL,
                expires_at=rt.clock.now() + timedelta(minutes=5),
            )
        )
        await session.commit()

    response = await callback(client, "an-instagram-state-0123456789abcdef", "code")

    assert _returned(response) == {"channel": "x", "result": "oauth_state_invalid"}
