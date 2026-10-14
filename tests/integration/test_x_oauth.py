"""Connecting X through OAuth 2.0 with PKCE, and keeping the tokens fresh (FR-7, architecture §13).

The round trip, the state and the refresh loop are channel-neutral (`connections/oauth.py`); X is
the first provider. X itself is `FakeX` behind `httpx.MockTransport`.
"""

import asyncio
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.promokit import FakePromoKit
from tests.fakes.x import CLIENT_ID, CLIENT_SECRET, CREATE, TOKEN, FakeX, error_response
from tests.helpers import Org, get_item, make_org
from tests.scheduling import audit_actions, metric, tick
from tests.xposting import (
    REDIRECT_URI,
    SCOPES,
    callback,
    connect_x,
    post_due,
    result_of,
    start_oauth,
    state_of,
    x_connection,
    x_settings,
    x_transport,
)

from promotor import observability, worker
from promotor.channels.base import PermanentError, TransientError
from promotor.config import Settings
from promotor.connections import crypto, oauth, service
from promotor.db.models import OAuthState
from promotor.runtime import Runtime
from promotor.schemas.enums import ConnectionChannel, OAuthChannel
from promotor.webhooks import outbound

REFRESH_FAILURES = "promotor_token_refresh_failures_total"


@pytest.fixture
def x(clock: FakeClock) -> FakeX:
    return FakeX(clock)


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return x_settings(settings)


@pytest.fixture
def transport(promokit: FakePromoKit, host: FakeHost, x: FakeX) -> httpx.MockTransport:
    return x_transport(promokit, host, x)


@pytest.fixture
def failures_before() -> float:
    """The refresh-failure count when the test began: the registry is shared by every test."""
    return metric(REFRESH_FAILURES, channel="x")


async def _states(rt: Runtime) -> int:
    async with rt.sessionmaker() as session:
        return await session.scalar(select(func.count()).select_from(OAuthState)) or 0


async def _credentials(rt: Runtime, org: Org) -> dict[str, Any]:
    async with rt.sessionmaker() as session:
        _, credentials = await service.load_credentials(rt, session, org.id, ConnectionChannel.X)
    return credentials


async def _started(client: httpx.AsyncClient, org: Org) -> str:
    response = await start_oauth(client, org)
    assert response.status_code == 200, response.text
    url: str = response.json()["authorization_url"]
    return url


# --- Start --------------------------------------------------------------------------------------


async def test_start_returns_xs_authorise_url_with_pkce_and_least_privilege_scopes(
    client: httpx.AsyncClient, org: Org, rt: Runtime, clock: FakeClock
) -> None:
    response = await start_oauth(client, org)

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"authorization_url", "expires_at"}
    url = httpx.URL(body["authorization_url"])
    assert str(url.copy_with(query=None)) == "https://x.com/i/oauth2/authorize"
    query = dict(url.params)
    assert set(query) == {
        "response_type", "client_id", "redirect_uri", "scope", "state", "code_challenge",
        "code_challenge_method",
    }  # fmt: skip
    assert query["response_type"] == "code"
    assert query["client_id"] == CLIENT_ID
    assert query["redirect_uri"] == REDIRECT_URI
    assert query["code_challenge_method"] == "S256"
    # Publish, read the account's own posts and their metrics, refresh — and nothing more
    # (NFR-3, FR-7).
    assert query["scope"].split() == SCOPES
    assert len(query["state"]) >= 32

    async with rt.sessionmaker() as session:
        stored = await session.scalar(select(OAuthState))
    assert stored is not None
    assert (stored.state, stored.organisation_id, stored.channel) == (query["state"], org.id, "x")
    assert stored.expires_at == clock.now() + timedelta(seconds=oauth.STATE_TTL_SECONDS)
    assert body["expires_at"] == stored.expires_at.isoformat().replace("+00:00", "Z")
    # The verifier is stored encrypted; the URL carries only its S256 challenge.
    assert stored.verifier_enc is not None
    verifier = crypto.decrypt_credentials(rt.settings, stored.verifier_enc)["verifier"]
    assert 43 <= len(verifier) <= 128
    assert verifier not in stored.verifier_enc
    assert verifier not in response.text
    assert query["code_challenge"] == oauth.pkce_challenge(verifier)
    assert CLIENT_SECRET not in response.text


async def test_each_start_has_its_own_state_and_verifier(
    client: httpx.AsyncClient, org: Org
) -> None:
    first = httpx.URL(await _started(client, org)).params
    second = httpx.URL(await _started(client, org)).params
    assert first["state"] != second["state"]
    assert first["code_challenge"] != second["code_challenge"]


async def test_start_is_audited_with_the_member_of_staff(
    client: httpx.AsyncClient, org: Org
) -> None:
    await _started(client, org)
    audit = await client.get("/v1/audit", headers=org.headers)
    [entry] = audit.json()["entries"]
    assert (entry["action"], entry["actor_ref"]) == ("connection.oauth_started", "staff-42")
    assert entry["detail"] == {"channel": "x"}


async def test_start_needs_an_api_key(client: httpx.AsyncClient) -> None:
    response = await client.post("/v1/connections/x/oauth/start")
    assert response.status_code == 401


@pytest.mark.parametrize("missing", ["x_client_id", "oauth_redirect_base_url"])
async def test_start_is_refused_when_x_is_not_configured(
    client: httpx.AsyncClient, org: Org, rt: Runtime, missing: str
) -> None:
    rt.settings = rt.settings.model_copy(update={missing: None})
    response = await start_oauth(client, org)
    assert response.status_code == 409
    assert response.json() == {"error": "oauth_not_configured", "details": {"channel": "x"}}
    assert await _states(rt) == 0


async def test_email_has_no_oauth_flow(client: httpx.AsyncClient, org: Org) -> None:
    assert (await start_oauth(client, org, "email")).status_code == 400


# --- Callback -----------------------------------------------------------------------------------


async def test_the_callback_stores_encrypted_tokens_and_the_account(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, clock: FakeClock
) -> None:
    connected = await connect_x(client, org, x)

    assert connected["channel"] == "x"
    assert connected["status"] == "connected"
    assert connected["account_ref"] == "@thecentre"
    assert sorted(connected["scopes"]) == sorted(SCOPES)
    assert connected["settings"] == {"user_id": "2244994945", "username": "thecentre"}
    assert connected["expires_at"] == (clock.now() + timedelta(hours=2)).isoformat().replace(
        "+00:00", "Z"
    )
    # The tokens X issued are stored, encrypted, and are in no response (NFR-3).
    access_token, refresh_token = x.issued_tokens
    assert await _credentials(rt, org) == {
        "access_token": access_token,
        "refresh_token": refresh_token,
    }
    connection = await x_connection(rt, org)
    assert connection is not None
    listed = await client.get("/v1/connections", headers=org.headers)
    assert listed.json()["connections"] == [connected]
    for token in x.issued_tokens:
        assert token not in connection.credentials_enc
        assert token not in listed.text + str(connected)

    # The exchange: a confidential client (HTTP Basic), the code, the redirect URI, the verifier.
    [exchange] = x.of(TOKEN)
    assert exchange.headers["authorization"].startswith("Basic ")
    assert exchange.headers["content-type"] == "application/x-www-form-urlencoded"
    assert exchange.body is not None
    assert set(exchange.body) == {"grant_type", "code", "redirect_uri", "code_verifier"}
    assert exchange.body["grant_type"] == "authorization_code"
    assert exchange.body["redirect_uri"] == REDIRECT_URI
    assert (
        oauth.pkce_challenge(exchange.body["code_verifier"])
        == (x.authorizations[0]["code_challenge"])
    )
    assert await audit_actions_of(client, org) == [
        "connection.connected",
        "connection.oauth_started",
    ]


async def audit_actions_of(client: httpx.AsyncClient, org: Org) -> list[str]:
    audit = await client.get("/v1/audit", headers=org.headers)
    return sorted(entry["action"] for entry in audit.json()["entries"])


async def test_the_callback_needs_no_api_key_and_connects_the_organisation_that_started(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX
) -> None:
    other = await make_org(rt, "Another centre")
    url = await _started(client, org)

    response = await callback(client, state_of(url), x.authorize(url))

    assert response.status_code == 200
    # The state binds the round trip to the organisation: only that one is connected.
    assert await x_connection(rt, org) is not None
    assert await x_connection(rt, other) is None
    assert (await client.get("/v1/connections", headers=other.headers)).json() == {
        "connections": []
    }


async def test_a_public_client_sends_its_id_in_the_form(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX
) -> None:
    rt.settings = rt.settings.model_copy(update={"x_client_secret": None})
    url = await _started(client, org)
    await callback(client, state_of(url), x.authorize(url))

    [exchange] = x.of(TOKEN)
    assert "authorization" not in exchange.headers
    assert exchange.body is not None and exchange.body["client_id"] == CLIENT_ID


async def test_connecting_again_replaces_the_tokens(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX
) -> None:
    await connect_x(client, org, x)
    first = await _credentials(rt, org)
    async with rt.sessionmaker() as session:
        await service.mark_expired(rt, session, org.id, ConnectionChannel.X)
        await session.commit()

    again = await connect_x(client, org, x)

    assert again["status"] == "connected"
    second = await _credentials(rt, org)
    assert second["access_token"] != first["access_token"]
    [listed] = (await client.get("/v1/connections", headers=org.headers)).json()["connections"]
    assert listed == again


# --- A bad state is rejected ---------------------------------------------------------------------


async def _assert_state_rejected(response: httpx.Response) -> None:
    assert response.status_code == 400, response.text
    assert result_of(response) == "oauth_state_invalid"


async def test_a_callback_with_an_unknown_state_is_rejected(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX
) -> None:
    url = await _started(client, org)
    code = x.authorize(url)

    await _assert_state_rejected(await callback(client, "not-a-state-promo-tor-issued", code))

    assert x.calls == []
    assert await x_connection(rt, org) is None


async def test_a_callback_with_an_unknown_state_cannot_mask_words_in_the_logs(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The redirect carries no API key. A caller without a state promo-tor issued must not be
    able to add a value of its own choosing to the values that are masked in every log record
    and stored failure detail."""
    monkeypatch.setattr(observability, "_known_secrets", set())
    chosen = "connection_expired"

    await _assert_state_rejected(await callback(client, "not-a-state-promo-tor-issued", chosen))

    assert observability.redact_text(f"failed: {chosen}") == f"failed: {chosen}"


async def test_a_callback_with_an_expired_state_is_rejected(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, clock: FakeClock
) -> None:
    url = await _started(client, org)
    code = x.authorize(url)
    clock.advance(oauth.STATE_TTL_SECONDS)

    await _assert_state_rejected(await callback(client, state_of(url), code))

    assert x.calls == []
    assert await x_connection(rt, org) is None
    # An expired state is gone for good, not left to be tried again.
    assert await _states(rt) == 0


async def test_a_state_works_until_just_before_it_expires(
    client: httpx.AsyncClient, org: Org, x: FakeX, clock: FakeClock
) -> None:
    url = await _started(client, org)
    code = x.authorize(url)
    clock.advance(oauth.STATE_TTL_SECONDS - 1)
    assert (await callback(client, state_of(url), code)).status_code == 200


async def test_a_callback_with_a_reused_state_is_rejected(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX
) -> None:
    url = await _started(client, org)
    first = await callback(client, state_of(url), x.authorize(url))
    assert first.status_code == 200
    before = await _credentials(rt, org)
    calls = len(x.calls)

    # The same redirect again — or an attacker replaying the state with a code of their own.
    await _assert_state_rejected(await callback(client, state_of(url), x.authorize(url)))

    assert len(x.calls) == calls
    assert await _credentials(rt, org) == before


async def test_a_state_is_used_up_even_when_the_exchange_fails(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX
) -> None:
    url = await _started(client, org)

    refused = await callback(client, state_of(url), "a-code-x-never-issued")

    assert refused.status_code == 400
    assert result_of(refused) == "oauth_exchange_failed"
    assert await x_connection(rt, org) is None
    assert await _states(rt) == 0
    # A good code does not rescue the state.
    await _assert_state_rejected(await callback(client, state_of(url), x.authorize(url)))


async def test_a_state_for_another_channel_is_rejected(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX
) -> None:
    async with rt.sessionmaker() as session:
        session.add(
            OAuthState(
                state="an-instagram-state-0123456789abcdef",
                organisation_id=org.id,
                channel="instagram",
                verifier_enc=None,
                expires_at=rt.clock.now() + timedelta(minutes=5),
            )
        )
        await session.commit()

    response = await callback(client, "an-instagram-state-0123456789abcdef", "code")

    await _assert_state_rejected(response)
    assert x.calls == []


async def test_starting_again_clears_states_nobody_came_back_with(
    client: httpx.AsyncClient, org: Org, rt: Runtime, clock: FakeClock
) -> None:
    await _started(client, org)
    clock.advance(oauth.STATE_TTL_SECONDS + 1)
    await _started(client, org)
    assert await _states(rt) == 1


@pytest.mark.parametrize(
    "params", [{}, {"state": "s"}, {"code": "c"}, {"state": "", "code": "c"}, {"error": "e"}]
)
async def test_a_callback_without_a_known_state_is_a_page_not_json(
    client: httpx.AsyncClient, params: dict[str, str]
) -> None:
    response = await client.get("/v1/connections/x/oauth/callback", params=params)
    assert response.status_code == 400
    assert result_of(response) == "oauth_state_invalid"


async def test_x_being_down_during_the_exchange_is_a_502(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX
) -> None:
    url = await _started(client, org)
    code = x.authorize(url)
    x.unreachable = True

    response = await callback(client, state_of(url), code)

    assert response.status_code == 502
    assert result_of(response) == "oauth_provider_unavailable"
    assert await x_connection(rt, org) is None


async def test_nothing_is_stored_when_x_does_not_name_the_account(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX
) -> None:
    url = await _started(client, org)
    x.fail("me", "service_unavailable")

    response = await callback(client, state_of(url), x.authorize(url))

    assert response.status_code == 502
    assert await x_connection(rt, org) is None


# --- Disconnect ---------------------------------------------------------------------------------


async def test_disconnecting_x_deletes_the_tokens_and_fails_the_next_post(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, campaign: dict[str, Any]
) -> None:
    await connect_x(client, org, x)
    post = await post_due(client, org, campaign)

    response = await client.delete("/v1/connections/x", headers=org.headers)

    assert response.status_code == 204
    assert await x_connection(rt, org) is None
    assert (await client.get("/v1/connections", headers=org.headers)).json() == {"connections": []}
    await tick(rt)
    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "connection_missing")
    assert x.of(CREATE) == []
    assert "connection.disconnected" in await audit_actions_of(client, org)
    # Nothing is left to refresh.
    await oauth.refresh_due(rt, rt.clock.now() + timedelta(hours=3))
    assert len(x.of(TOKEN)) == 1


# --- Token refresh ------------------------------------------------------------------------------


async def test_a_token_is_refreshed_shortly_before_it_expires(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, clock: FakeClock
) -> None:
    connected = await connect_x(client, org, x)
    first = await _credentials(rt, org)

    # Not yet near its end: nothing is asked of X.
    clock.advance(timedelta(hours=2) - timedelta(seconds=oauth.REFRESH_MARGIN_SECONDS + 1))
    await oauth.refresh_due(rt, clock.now())
    assert len(x.of(TOKEN)) == 1
    assert await _credentials(rt, org) == first

    clock.advance(1)
    await oauth.refresh_due(rt, clock.now())

    exchange, refresh = x.of(TOKEN)
    assert refresh.body == {"grant_type": "refresh_token", "refresh_token": first["refresh_token"]}
    assert refresh.headers["authorization"] == exchange.headers["authorization"]
    second = await _credentials(rt, org)
    # X's refresh tokens work once: both new tokens are stored.
    assert second == {"access_token": x.issued_tokens[2], "refresh_token": x.issued_tokens[3]}
    connection = await x_connection(rt, org)
    assert connection is not None
    assert connection.status == "connected"
    assert connection.expires_at == clock.now() + timedelta(hours=2)
    # The account and its settings are untouched.
    assert (connection.account_ref, connection.settings) == (
        connected["account_ref"],
        connected["settings"],
    )
    assert sorted(connection.scopes) == sorted(SCOPES)

    # Refreshed: the next ticks ask nothing more.
    await oauth.refresh_due(rt, clock.now())
    assert len(x.of(TOKEN)) == 2


async def test_refreshing_keeps_a_connection_alive_for_days(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    clock: FakeClock,
    failures_before: float,
) -> None:
    await connect_x(client, org, x)
    for _ in range(36):
        clock.advance(timedelta(hours=1, minutes=50))
        await oauth.refresh_due(rt, clock.now())
    connection = await x_connection(rt, org)
    assert connection is not None and connection.status == "connected"
    assert len(x.of(TOKEN)) == 37
    assert metric(REFRESH_FAILURES, channel="x") == failures_before


async def test_a_refused_refresh_expires_the_connection_and_the_next_due_item_fails(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    clock: FakeClock,
    campaign: dict[str, Any],
    host: FakeHost,
    failures_before: float,
) -> None:
    await connect_x(client, org, x)
    x.end_refresh_tokens()
    clock.advance(timedelta(hours=1, minutes=50))

    await oauth.refresh_due(rt, clock.now())

    connection = await x_connection(rt, org)
    assert connection is not None and connection.status == "expired"
    # Counted (NFR-5) and audited.
    assert metric(REFRESH_FAILURES, channel="x") == failures_before + 1
    assert "connection.expired" in await audit_actions_of(client, org)
    # The host is told, so staff see it before a post fails (#63).
    await outbound.deliver_due(rt, clock.now())
    [notice] = host.of_type("connection.unusable")
    assert notice["data"] == {"channel": "x", "status": "expired"}
    [listed] = (await client.get("/v1/connections", headers=org.headers)).json()["connections"]
    assert listed["status"] == "expired"

    # The next due item fails with a clear status; it is not dropped, and not sent (FR-7).
    post = await post_due(client, org, campaign)
    await tick(rt)
    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "connection_expired")
    assert "connect it again" in item["failure_detail"]
    assert x.of(CREATE) == []
    assert "item.failed" in await audit_actions(client, org, post["id"])

    # An expired connection is left alone: no more refresh attempts, no more counts.
    await oauth.refresh_due(rt, clock.now())
    assert len(x.of(TOKEN)) == 2
    assert metric(REFRESH_FAILURES, channel="x") == failures_before + 1

    # Connecting again makes it usable.
    await connect_x(client, org, x)
    retry = await post_due(client, org, campaign, variant="mid")
    await tick(rt)
    assert (await get_item(client, org, retry["id"]))["status"] == "published"


async def test_a_refresh_x_could_not_answer_is_counted_and_tried_again(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    clock: FakeClock,
    failures_before: float,
) -> None:
    await connect_x(client, org, x)
    clock.advance(timedelta(hours=1, minutes=50))
    x.fail(TOKEN, "service_unavailable")
    x.fail(TOKEN, "rate_limited")
    x.time_out(TOKEN, applied=False)

    for failures in (1, 2, 3):
        await oauth.refresh_due(rt, clock.now())
        connection = await x_connection(rt, org)
        # X being down says nothing about the tokens: the connection stays usable.
        assert connection is not None and connection.status == "connected"
        assert metric(REFRESH_FAILURES, channel="x") == failures_before + failures
        wait = oauth.refresh_retry_seconds(failures)
        assert connection.refresh_failures == failures
        assert connection.refresh_retry_at == clock.now() + timedelta(seconds=wait)
        # Not tried again before its time: not at each tick.
        await oauth.refresh_due(rt, clock.now())
        assert len(x.of(TOKEN)) == 1 + failures
        clock.advance(wait)

    await oauth.refresh_due(rt, clock.now())
    connection = await x_connection(rt, org)
    assert connection is not None
    assert connection.expires_at == clock.now() + timedelta(hours=2)
    assert (connection.refresh_failures, connection.refresh_retry_at) == (0, None)
    assert metric(REFRESH_FAILURES, channel="x") == failures_before + 3


def test_the_wait_between_refresh_attempts_doubles_up_to_an_hour() -> None:
    assert [oauth.refresh_retry_seconds(n) for n in (1, 2, 3, 6, 7, 20)] == [
        60,
        120,
        240,
        1920,
        3600,
        3600,
    ]


async def test_a_refused_client_secret_does_not_expire_the_connection(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    clock: FakeClock,
    host: FakeHost,
    failures_before: float,
) -> None:
    """X refuses promo-tor's client (a wrong or missing secret, after a change of the
    deployment's secrets): the refresh token is not at fault, so it is kept and tried again
    (#63)."""
    await connect_x(client, org, x)
    first = await _credentials(rt, org)
    clock.advance(timedelta(hours=1, minutes=50))
    x.respond(TOKEN, error_response("client_invalid"))

    await oauth.refresh_due(rt, clock.now())

    connection = await x_connection(rt, org)
    assert connection is not None and connection.status == "connected"
    assert connection.refresh_failures == 1
    assert metric(REFRESH_FAILURES, channel="x") == failures_before + 1
    await outbound.deliver_due(rt, clock.now())
    assert host.of_type("connection.unusable") == []

    # The settings are put right: the next try, after the wait, works with the same token.
    clock.advance(oauth.refresh_retry_seconds(1))
    await oauth.refresh_due(rt, clock.now())
    refresh = x.of(TOKEN)[-1]
    assert refresh.body == {"grant_type": "refresh_token", "refresh_token": first["refresh_token"]}
    connection = await x_connection(rt, org)
    assert connection is not None and connection.status == "connected"
    assert connection.expires_at == clock.now() + timedelta(hours=2)


async def test_an_adapter_waits_for_the_retry_time_of_a_failed_refresh(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, clock: FakeClock
) -> None:
    await connect_x(client, org, x)
    clock.advance(timedelta(hours=2))
    x.fail(TOKEN, "service_unavailable")
    with pytest.raises(TransientError):
        await oauth.fresh_credentials(rt, org.id, OAuthChannel.X)

    # Each use does not ask X again before the retry time.
    with pytest.raises(TransientError):
        await oauth.fresh_credentials(rt, org.id, OAuthChannel.X)
    assert len(x.of(TOKEN)) == 2

    clock.advance(oauth.refresh_retry_seconds(1))
    _, credentials = await oauth.fresh_credentials(rt, org.id, OAuthChannel.X)
    assert credentials == await _credentials(rt, org)
    assert len(x.of(TOKEN)) == 3


async def test_two_refreshes_at_the_same_time_ask_x_once(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker's refresh loop and an adapter (or two processes) refresh one connection at
    the same moment. X's refresh token works once: if both sent it, the second would be
    refused and the connection lost. The row lock lets one through; the other uses its tokens
    (#63)."""
    await connect_x(client, org, x)
    clock.advance(timedelta(hours=2))
    send = oauth._send
    in_flight = 0
    most_in_flight = 0

    async def slow_send(rt: Runtime, method: str, url: str, **kwargs: Any) -> httpx.Response:
        # X takes its time: the other refresh has every chance to start meanwhile.
        nonlocal in_flight, most_in_flight
        in_flight += 1
        most_in_flight = max(most_in_flight, in_flight)
        try:
            await asyncio.sleep(0.2)
            return await send(rt, method, url, **kwargs)
        finally:
            in_flight -= 1

    monkeypatch.setattr(oauth, "_send", slow_send)

    results = await asyncio.gather(
        oauth.fresh_credentials(rt, org.id, OAuthChannel.X),
        oauth.fresh_credentials(rt, org.id, OAuthChannel.X),
        oauth.refresh_due(rt, clock.now()),
    )

    assert len(x.of(TOKEN)) == 2
    assert most_in_flight == 1
    stored = await _credentials(rt, org)
    assert results[0][1] == results[1][1] == stored
    connection = await x_connection(rt, org)
    assert connection is not None and connection.status == "connected"
    assert connection.expires_at == clock.now() + timedelta(hours=2)


async def test_a_refresh_stores_the_new_tokens_when_its_caller_is_cancelled(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The process stops, or a time limit ends the caller, while X answers a refresh. X has
    ended the old refresh token by then, so the new one must still be stored (#63)."""
    await connect_x(client, org, x)
    first = await _credentials(rt, org)
    clock.advance(timedelta(hours=2))
    send = oauth._send
    sent, answer = asyncio.Event(), asyncio.Event()

    async def held_send(rt: Runtime, method: str, url: str, **kwargs: Any) -> httpx.Response:
        response = await send(rt, method, url, **kwargs)
        sent.set()
        await answer.wait()
        return response

    monkeypatch.setattr(oauth, "_send", held_send)
    caller = asyncio.create_task(oauth.fresh_credentials(rt, org.id, OAuthChannel.X))
    await sent.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    answer.set()

    async def stored() -> dict[str, Any]:
        while (credentials := await _credentials(rt, org)) == first:
            await asyncio.sleep(0.01)
        return credentials

    credentials = await asyncio.wait_for(stored(), timeout=5)
    assert credentials["refresh_token"] == x.issued_tokens[-1]
    connection = await x_connection(rt, org)
    assert connection is not None and connection.status == "connected"


async def test_a_shutdown_waits_for_a_refresh_whose_caller_was_cancelled(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    x: FakeX,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A time limit cancels the caller of a refresh, then the worker stops. The shutdown waits
    for the refresh, so the database is not closed before the new tokens are stored (#63)."""
    await connect_x(client, org, x)
    clock.advance(timedelta(hours=2))
    send = oauth._send
    sent, answer = asyncio.Event(), asyncio.Event()

    async def held_send(rt: Runtime, method: str, url: str, **kwargs: Any) -> httpx.Response:
        response = await send(rt, method, url, **kwargs)
        sent.set()
        await answer.wait()
        return response

    monkeypatch.setattr(oauth, "_send", held_send)
    caller = asyncio.create_task(oauth.fresh_credentials(rt, org.id, OAuthChannel.X))
    await sent.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    asyncio.get_running_loop().call_later(0.05, answer.set)

    await asyncio.wait_for(worker.wait_for_background(), timeout=5)

    assert not oauth._refreshes
    credentials = await _credentials(rt, org)
    assert credentials["refresh_token"] == x.issued_tokens[-1]


async def test_one_connection_failing_does_not_stop_the_others_being_refreshed(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, clock: FakeClock
) -> None:
    other = await make_org(rt, "Another centre")
    await connect_x(client, org, x)
    doomed = (await _credentials(rt, org))["refresh_token"]
    clock.advance(60)
    await connect_x(client, other, x)
    x._refresh_tokens.discard(doomed)
    clock.advance(timedelta(hours=1, minutes=50))

    await oauth.refresh_due(rt, clock.now())

    first, second = await x_connection(rt, org), await x_connection(rt, other)
    assert first is not None and first.status == "expired"
    assert second is not None and second.status == "connected"
    assert second.expires_at == clock.now() + timedelta(hours=2)


async def test_an_adapter_refreshes_a_token_the_worker_missed(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, clock: FakeClock
) -> None:
    """The worker was down for longer than the token lives. The refresh token is still good, so
    the first use refreshes instead of failing the item."""
    await connect_x(client, org, x)
    stale = await _credentials(rt, org)
    clock.advance(timedelta(hours=5))

    connection, credentials = await oauth.fresh_credentials(rt, org.id, OAuthChannel.X)

    assert credentials["access_token"] != stale["access_token"]
    assert credentials == await _credentials(rt, org)
    assert connection.expires_at == clock.now() + timedelta(hours=2)
    # A token with time left is used as it is.
    await oauth.fresh_credentials(rt, org.id, OAuthChannel.X)
    assert len(x.of(TOKEN)) == 2


async def test_fresh_credentials_reports_a_connection_that_cannot_be_used(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, clock: FakeClock
) -> None:
    with pytest.raises(PermanentError) as missing:
        await oauth.fresh_credentials(rt, org.id, OAuthChannel.X)
    assert missing.value.failure_code == "connection_missing"

    await connect_x(client, org, x)
    clock.advance(timedelta(hours=5))
    x.unreachable = True
    with pytest.raises(TransientError):
        await oauth.fresh_credentials(rt, org.id, OAuthChannel.X)
    x.unreachable = False
    x.end_refresh_tokens()
    clock.advance(oauth.refresh_retry_seconds(1))
    with pytest.raises(PermanentError) as expired:
        await oauth.fresh_credentials(rt, org.id, OAuthChannel.X)
    assert expired.value.failure_code == "connection_expired"
    connection = await x_connection(rt, org)
    assert connection is not None and connection.status == "expired"


async def test_a_connection_without_a_refresh_token_expires_at_its_end(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, clock: FakeClock
) -> None:
    async with rt.sessionmaker() as session:
        await service.save_connection(
            rt,
            session,
            org.id,
            ConnectionChannel.X,
            credentials={"access_token": "at_only_0123456789abcdef"},
            scopes=["tweet.read"],
            account_ref="@thecentre",
            settings={"user_id": "2244994945", "username": "thecentre"},
            expires_at=clock.now() + timedelta(minutes=5),
        )
        await session.commit()

    await oauth.refresh_due(rt, clock.now())

    connection = await x_connection(rt, org)
    assert connection is not None and connection.status == "expired"
    assert x.calls == []


async def test_the_email_connection_is_never_refreshed(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, clock: FakeClock
) -> None:
    response = await client.put(
        "/v1/connections/email",
        json={"api_key": "re_test_Zk3vQ9pLm2Xa7Tn4Rb8Wc1Yd", "from_address": "news@centre.test"},
        headers=org.headers,
    )
    assert response.status_code == 200
    await oauth.refresh_due(rt, clock.now() + timedelta(days=400))
    assert x.calls == []
    [listed] = (await client.get("/v1/connections", headers=org.headers)).json()["connections"]
    assert listed["status"] == "connected"
