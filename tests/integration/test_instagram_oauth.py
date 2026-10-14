"""Connecting Instagram through Instagram Login, and keeping the long-lived token fresh (FR-7,
architecture §13).

The round trip, the state and the refresh loop are channel-neutral (`connections/oauth.py`) and
are covered for X in `test_x_oauth.py`; this module covers what the Instagram provider adds.
Instagram itself is `FakeInstagram` behind `httpx.MockTransport`.
"""

import io
import json
import logging
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
import structlog
from sqlalchemy import func, select
from tests.fakes.asset_store import FakeAssetStore
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.instagram import (
    APP_ID,
    APP_SECRET,
    CREATE,
    EXCHANGE,
    ME,
    REFRESH,
    TOKEN,
    FakeInstagram,
)
from tests.fakes.promokit import FakePromoKit
from tests.helpers import Org, get_item, make_org
from tests.instagramming import (
    IG_ID,
    LONG_LIVED_SECONDS,
    REDIRECT_URI,
    SCOPES,
    connect_instagram,
    instagram_connection,
    instagram_settings,
    instagram_transport,
    install_instagram_store,
    post_due,
)
from tests.scheduling import audit_actions, metric, tick
from tests.xposting import callback, result_of, start_oauth, state_of

from promotor import observability
from promotor.channels.base import PermanentError, TransientError
from promotor.config import Settings
from promotor.connections import oauth, service
from promotor.db.models import OAuthState
from promotor.runtime import Runtime
from promotor.schemas.enums import ConnectionChannel, OAuthChannel

REFRESH_FAILURES = "promotor_token_refresh_failures_total"
LIFETIME = timedelta(seconds=LONG_LIVED_SECONDS)
# The moment the refresh loop first takes the token: fifteen minutes before its end.
UNTIL_REFRESH = LIFETIME - timedelta(seconds=oauth.REFRESH_MARGIN_SECONDS)


@pytest.fixture
def instagram(clock: FakeClock) -> FakeInstagram:
    return FakeInstagram(clock)


@pytest.fixture
def logs(settings: Settings) -> Iterator[io.StringIO]:
    """The service's own log records, as JSON lines."""
    stream = io.StringIO()
    observability.configure_logging(settings, stream=stream)
    yield stream
    logging.getLogger().handlers = []
    logging.getLogger().setLevel(logging.WARNING)
    structlog.reset_defaults()


def _records(logs: io.StringIO, event: str) -> list[dict[str, Any]]:
    lines = [json.loads(line) for line in logs.getvalue().splitlines() if line.startswith("{")]
    return [line for line in lines if line.get("event") == event]


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return instagram_settings(settings)


@pytest.fixture
def transport(
    promokit: FakePromoKit, host: FakeHost, instagram: FakeInstagram
) -> httpx.MockTransport:
    return instagram_transport(promokit, host, instagram)


@pytest.fixture
def store(rt: Runtime, instagram: FakeInstagram) -> FakeAssetStore:
    return install_instagram_store(rt, instagram)


@pytest.fixture
def failures_before() -> float:
    """The refresh-failure count when the test began: the registry is shared by every test."""
    return metric(REFRESH_FAILURES, channel="instagram")


async def _states(rt: Runtime) -> int:
    async with rt.sessionmaker() as session:
        return await session.scalar(select(func.count()).select_from(OAuthState)) or 0


async def _credentials(rt: Runtime, org: Org) -> dict[str, Any]:
    async with rt.sessionmaker() as session:
        _, credentials = await service.load_credentials(
            rt, session, org.id, ConnectionChannel.INSTAGRAM
        )
    return credentials


async def _started(client: httpx.AsyncClient, org: Org) -> str:
    response = await start_oauth(client, org, "instagram")
    assert response.status_code == 200, response.text
    url: str = response.json()["authorization_url"]
    return url


async def _audit_actions(client: httpx.AsyncClient, org: Org) -> list[str]:
    audit = await client.get("/v1/audit", headers=org.headers)
    return sorted(entry["action"] for entry in audit.json()["entries"])


# --- Start --------------------------------------------------------------------------------------


async def test_start_returns_instagrams_authorise_url_with_least_privilege_scopes(
    client: httpx.AsyncClient, org: Org, rt: Runtime, clock: FakeClock
) -> None:
    response = await start_oauth(client, org, "instagram")

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"authorization_url", "expires_at"}
    url = httpx.URL(body["authorization_url"])
    assert str(url.copy_with(query=None)) == "https://www.instagram.com/oauth/authorize"
    query = dict(url.params)
    assert set(query) == {"response_type", "client_id", "redirect_uri", "scope", "state"}
    assert query["response_type"] == "code"
    assert query["client_id"] == APP_ID
    assert query["redirect_uri"] == REDIRECT_URI
    # Read the account, publish, read aggregate insights — and nothing more: no messages, no
    # comments (NFR-3, FR-7).
    assert query["scope"].split(",") == SCOPES
    assert len(query["state"]) >= 32
    assert APP_SECRET not in response.text

    async with rt.sessionmaker() as session:
        stored = await session.scalar(select(OAuthState))
    assert stored is not None
    assert (stored.state, stored.organisation_id, stored.channel) == (
        query["state"],
        org.id,
        "instagram",
    )
    assert stored.expires_at == clock.now() + timedelta(seconds=oauth.STATE_TTL_SECONDS)


async def test_start_is_audited_with_the_member_of_staff(
    client: httpx.AsyncClient, org: Org
) -> None:
    await _started(client, org)
    audit = await client.get("/v1/audit", headers=org.headers)
    [entry] = audit.json()["entries"]
    assert (entry["action"], entry["actor_ref"]) == ("connection.oauth_started", "staff-42")
    assert entry["detail"] == {"channel": "instagram"}


async def test_start_needs_an_api_key(client: httpx.AsyncClient) -> None:
    response = await client.post("/v1/connections/instagram/oauth/start")
    assert response.status_code == 401


@pytest.mark.parametrize(
    "missing", ["instagram_app_id", "instagram_app_secret", "oauth_redirect_base_url"]
)
async def test_start_is_refused_when_instagram_is_not_configured(
    client: httpx.AsyncClient, org: Org, rt: Runtime, missing: str
) -> None:
    rt.settings = rt.settings.model_copy(update={missing: None})
    response = await start_oauth(client, org, "instagram")
    assert response.status_code == 409
    assert response.json() == {
        "error": "oauth_not_configured",
        "details": {"channel": "instagram"},
    }
    assert await _states(rt) == 0


# --- Callback -----------------------------------------------------------------------------------


@pytest.mark.parametrize("flat_answers", [False, True])
async def test_the_callback_stores_the_encrypted_long_lived_token_and_the_account(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    clock: FakeClock,
    flat_answers: bool,
) -> None:
    # Instagram gives the token and the account inside a `data` list, or without it.
    instagram.flat_answers = flat_answers

    connected = await connect_instagram(client, org, instagram)

    assert connected["channel"] == "instagram"
    assert connected["status"] == "connected"
    # The account's ID is the account reference (FR-7).
    assert connected["account_ref"] == IG_ID
    assert connected["scopes"] == SCOPES
    assert connected["settings"] == {
        "user_id": IG_ID,
        "username": "thecentre",
        "account_type": "business",
    }
    assert connected["expires_at"] == (clock.now() + LIFETIME).isoformat().replace("+00:00", "Z")

    # Only the long-lived token is stored, encrypted, and it is in no response (NFR-3).
    short_lived, long_lived = instagram.issued_tokens
    assert await _credentials(rt, org) == {"access_token": long_lived}
    connection = await instagram_connection(rt, org)
    assert connection is not None
    listed = await client.get("/v1/connections", headers=org.headers)
    assert listed.json()["connections"] == [connected]
    for token in instagram.issued_tokens:
        assert token not in connection.credentials_enc
        assert token not in listed.text + str(connected)

    # The code exchange: the app's ID and secret, the code and the redirect URI, as a form.
    assert instagram.operations() == [TOKEN, EXCHANGE, ME]
    [exchange] = instagram.of(TOKEN)
    assert (exchange.method, exchange.host, exchange.path) == (
        "POST",
        "api.instagram.com",
        "/oauth/access_token",
    )
    assert exchange.headers["content-type"] == "application/x-www-form-urlencoded"
    assert exchange.body is not None
    assert set(exchange.body) == {
        "client_id", "client_secret", "grant_type", "redirect_uri", "code",
    }  # fmt: skip
    assert exchange.body["grant_type"] == "authorization_code"
    assert exchange.body["redirect_uri"] == REDIRECT_URI
    # Then the short-lived token is exchanged for the long-lived one …
    [long] = instagram.of(EXCHANGE)
    assert (long.host, long.path) == ("graph.instagram.com", "/access_token")
    assert long.query == {
        "grant_type": "ig_exchange_token",
        "client_secret": APP_SECRET,
        "access_token": short_lived,
    }
    # … which names the account.
    [me] = instagram.of(ME)
    assert me.path == "/v25.0/me"
    assert me.headers["authorization"] == f"Bearer {long_lived}"
    assert await _audit_actions(client, org) == [
        "connection.connected",
        "connection.oauth_started",
    ]


async def test_a_creator_account_can_be_connected(
    client: httpx.AsyncClient, org: Org, instagram: FakeInstagram
) -> None:
    instagram.account["account_type"] = "Media_Creator"
    connected = await connect_instagram(client, org, instagram)
    assert connected["settings"]["account_type"] == "media_creator"


@pytest.mark.parametrize(
    ("account_type", "stored"),
    [
        ("BUSINESS", "business"),
        ("Business", "business"),
        ("business", "business"),
        ("MEDIA_CREATOR", "media_creator"),
        ("Media_Creator", "media_creator"),
        (" Business\n", "business"),
    ],
)
async def test_a_professional_account_is_accepted_in_any_letter_case(
    client: httpx.AsyncClient,
    org: Org,
    instagram: FakeInstagram,
    logs: io.StringIO,
    account_type: str,
    stored: str,
) -> None:
    """Issue #62: Instagram's documentation writes `Business`, but a real Business account was
    refused. The letter case of the answer must not decide."""
    instagram.account["account_type"] = account_type

    connected = await connect_instagram(client, org, instagram)

    assert connected["status"] == "connected"
    # One form is stored, whatever Instagram's letter case was.
    assert connected["settings"]["account_type"] == stored
    # The log names the type that Instagram gave, and no token (EV-9).
    [record] = _records(logs, "instagram_account_accepted")
    assert record["account_type"] == account_type
    assert instagram.issued_tokens
    for token in instagram.issued_tokens:
        assert token not in logs.getvalue()


# `Creator` is not a value in Meta's documentation (see `connections/oauth.py`): unknown.
@pytest.mark.parametrize(
    "account_type", ["Personal", "PERSONAL", "personal", "Creator", "Unknown_Type", "", "  ", None]
)
async def test_a_personal_account_is_refused_with_a_clear_error(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    logs: io.StringIO,
    account_type: str | None,
) -> None:
    if account_type is None:
        del instagram.account["account_type"]
    else:
        instagram.account["account_type"] = account_type
    url = await _started(client, org)

    response = await callback(client, state_of(url), instagram.authorize(url), "instagram")

    assert response.status_code == 400
    assert result_of(response) == "instagram_account_not_professional"
    # What Instagram gave, as it gave it (issue #62), and what to do, in words for people.
    if not account_type:
        assert "Instagram gave no account type." in response.text
    else:
        assert f"Instagram gave the account type <code>{account_type}</code>." in response.text
    assert "Switch to professional account" in response.text
    # Nothing is stored, and the state is used up.
    assert await instagram_connection(rt, org) is None
    assert await _states(rt) == 0
    # The log names the type that Instagram gave, and no token (EV-9).
    [record] = _records(logs, "instagram_account_not_professional")
    assert record["account_type"] == account_type
    assert _records(logs, "instagram_account_accepted") == []
    assert instagram.issued_tokens
    for token in instagram.issued_tokens:
        assert token not in response.text
        assert token not in logs.getvalue()


async def test_an_account_type_that_is_not_text_is_refused(
    client: httpx.AsyncClient, org: Org, rt: Runtime, instagram: FakeInstagram
) -> None:
    instagram.account["account_type"] = 7  # type: ignore[assignment]  # not what Instagram documents
    url = await _started(client, org)

    response = await callback(client, state_of(url), instagram.authorize(url), "instagram")

    assert response.status_code == 400
    assert result_of(response) == "instagram_account_not_professional"
    assert "Instagram gave no account type." in response.text
    assert await instagram_connection(rt, org) is None


async def test_a_long_account_type_is_cut_in_the_refusal(
    client: httpx.AsyncClient, org: Org, instagram: FakeInstagram
) -> None:
    instagram.account["account_type"] = "x" * 500
    url = await _started(client, org)

    response = await callback(client, state_of(url), instagram.authorize(url), "instagram")

    assert f"<code>{'x' * 64}</code>" in response.text


async def test_the_fragment_instagram_adds_to_its_redirect_is_not_part_of_the_code(
    client: httpx.AsyncClient, org: Org, instagram: FakeInstagram
) -> None:
    url = await _started(client, org)
    code = instagram.authorize(url)

    response = await callback(client, state_of(url), code + "#_", "instagram")

    assert response.status_code == 200, response.text
    [exchange] = instagram.of(TOKEN)
    assert exchange.body is not None and exchange.body["code"] == code


async def test_the_callback_needs_no_api_key_and_connects_the_organisation_that_started(
    client: httpx.AsyncClient, org: Org, rt: Runtime, instagram: FakeInstagram
) -> None:
    other = await make_org(rt, "Another centre")
    url = await _started(client, org)

    response = await callback(client, state_of(url), instagram.authorize(url), "instagram")

    assert response.status_code == 200
    assert await instagram_connection(rt, org) is not None
    assert await instagram_connection(rt, other) is None


async def test_connecting_again_replaces_the_token(
    client: httpx.AsyncClient, org: Org, rt: Runtime, instagram: FakeInstagram
) -> None:
    await connect_instagram(client, org, instagram)
    first = await _credentials(rt, org)
    async with rt.sessionmaker() as session:
        await service.mark_expired(rt, session, org.id, ConnectionChannel.INSTAGRAM)
        await session.commit()

    again = await connect_instagram(client, org, instagram)

    assert again["status"] == "connected"
    assert (await _credentials(rt, org))["access_token"] != first["access_token"]


async def test_a_code_instagram_refuses_is_a_400_and_uses_up_the_state(
    client: httpx.AsyncClient, org: Org, rt: Runtime, instagram: FakeInstagram
) -> None:
    url = await _started(client, org)

    refused = await callback(client, state_of(url), "a-code-instagram-never-issued", "instagram")

    assert refused.status_code == 400
    assert result_of(refused) == "oauth_exchange_failed"
    assert await instagram_connection(rt, org) is None
    assert await _states(rt) == 0
    again = await callback(client, state_of(url), instagram.authorize(url), "instagram")
    assert result_of(again) == "oauth_state_invalid"


async def test_an_x_state_does_not_work_on_the_instagram_callback(
    client: httpx.AsyncClient, org: Org, rt: Runtime, instagram: FakeInstagram
) -> None:
    async with rt.sessionmaker() as session:
        session.add(
            OAuthState(
                state="an-x-state-0123456789abcdef0123456789",
                organisation_id=org.id,
                channel="x",
                verifier_enc=None,
                expires_at=rt.clock.now() + timedelta(minutes=5),
            )
        )
        await session.commit()

    response = await callback(client, "an-x-state-0123456789abcdef0123456789", "code", "instagram")

    assert response.status_code == 400
    assert result_of(response) == "oauth_state_invalid"
    assert instagram.calls == []


@pytest.mark.parametrize("operation", [TOKEN, EXCHANGE, ME])
async def test_instagram_not_answering_during_the_round_trip_is_a_502(
    client: httpx.AsyncClient, org: Org, rt: Runtime, instagram: FakeInstagram, operation: str
) -> None:
    url = await _started(client, org)
    code = instagram.authorize(url)
    if operation == TOKEN:
        instagram.unreachable = True
    else:
        instagram.fail(operation, "service_unavailable")

    response = await callback(client, state_of(url), code, "instagram")

    assert response.status_code == 502
    assert result_of(response) == "oauth_provider_unavailable"
    assert await instagram_connection(rt, org) is None


async def test_nothing_is_stored_when_the_long_lived_exchange_is_refused(
    client: httpx.AsyncClient, org: Org, rt: Runtime, instagram: FakeInstagram
) -> None:
    url = await _started(client, org)
    instagram.fail(EXCHANGE, "token_invalid")

    response = await callback(client, state_of(url), instagram.authorize(url), "instagram")

    assert response.status_code == 400
    assert result_of(response) == "oauth_exchange_failed"
    assert await instagram_connection(rt, org) is None


# --- Disconnect ---------------------------------------------------------------------------------


async def test_disconnecting_instagram_deletes_the_token_and_fails_the_next_post(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    store: FakeAssetStore,
    campaign: dict[str, Any],
) -> None:
    await connect_instagram(client, org, instagram)
    post = await post_due(client, org, campaign)

    response = await client.delete("/v1/connections/instagram", headers=org.headers)

    assert response.status_code == 204
    assert await instagram_connection(rt, org) is None
    assert (await client.get("/v1/connections", headers=org.headers)).json() == {"connections": []}
    await tick(rt)
    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "connection_missing")
    assert instagram.of(CREATE) == []
    assert "connection.disconnected" in await _audit_actions(client, org)
    # Nothing is left to refresh.
    await oauth.refresh_due(rt, rt.clock.now() + timedelta(days=90))
    assert instagram.of(REFRESH) == []


# --- Token refresh ------------------------------------------------------------------------------


async def test_the_long_lived_token_is_refreshed_before_it_expires(
    client: httpx.AsyncClient, org: Org, rt: Runtime, instagram: FakeInstagram, clock: FakeClock
) -> None:
    connected = await connect_instagram(client, org, instagram)
    first = await _credentials(rt, org)

    # Not yet near its end: nothing is asked of Instagram.
    clock.advance(UNTIL_REFRESH - timedelta(seconds=1))
    await oauth.refresh_due(rt, clock.now())
    assert instagram.of(REFRESH) == []

    clock.advance(1)
    await oauth.refresh_due(rt, clock.now())

    [refresh] = instagram.of(REFRESH)
    assert (refresh.method, refresh.host, refresh.path) == (
        "GET",
        "graph.instagram.com",
        "/refresh_access_token",
    )
    # The token refreshes itself: no app secret, no refresh token.
    assert refresh.query == {
        "grant_type": "ig_refresh_token",
        "access_token": first["access_token"],
    }
    assert await _credentials(rt, org) == {"access_token": instagram.issued_tokens[-1]}
    assert instagram.issued_tokens[-1] != first["access_token"]
    connection = await instagram_connection(rt, org)
    assert connection is not None
    assert connection.status == "connected"
    assert connection.expires_at == clock.now() + LIFETIME
    # The account, its settings and its scopes are untouched.
    assert (connection.account_ref, connection.settings, connection.scopes) == (
        connected["account_ref"],
        connected["settings"],
        connected["scopes"],
    )

    # Refreshed: the next ticks ask nothing more.
    await oauth.refresh_due(rt, clock.now())
    assert len(instagram.of(REFRESH)) == 1


async def test_refreshing_keeps_a_connection_alive_for_a_year(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    store: FakeAssetStore,
    campaign: dict[str, Any],
    clock: FakeClock,
    failures_before: float,
) -> None:
    await connect_instagram(client, org, instagram)
    for _ in range(7):
        clock.advance(UNTIL_REFRESH + timedelta(minutes=1))
        await oauth.refresh_due(rt, clock.now())
    connection = await instagram_connection(rt, org)
    assert connection is not None and connection.status == "connected"
    assert len(instagram.of(REFRESH)) == 7
    assert metric(REFRESH_FAILURES, channel="instagram") == failures_before


async def test_a_refused_refresh_expires_the_connection_and_the_next_due_item_fails(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    store: FakeAssetStore,
    clock: FakeClock,
    event: dict[str, Any],
    failures_before: float,
) -> None:
    await connect_instagram(client, org, instagram)
    # The user removed the app at Instagram: the token no longer refreshes.
    instagram.revoke_access()
    clock.advance(UNTIL_REFRESH)

    await oauth.refresh_due(rt, clock.now())

    connection = await instagram_connection(rt, org)
    assert connection is not None and connection.status == "expired"
    # Counted (NFR-5) and audited.
    assert metric(REFRESH_FAILURES, channel="instagram") == failures_before + 1
    assert "connection.expired" in await _audit_actions(client, org)
    [listed] = (await client.get("/v1/connections", headers=org.headers)).json()["connections"]
    assert listed["status"] == "expired"

    # The next due item fails with a clear status; it is not dropped, and not sent (FR-7).
    campaign = await _campaign(client, org, event)
    post = await post_due(client, org, campaign)
    await tick(rt)
    item = await get_item(client, org, post["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "connection_expired")
    assert "connect it again" in item["failure_detail"]
    assert instagram.of(CREATE) == []
    assert "item.failed" in await audit_actions(client, org, post["id"])

    # An expired connection is left alone: no more refresh attempts, no more counts.
    await oauth.refresh_due(rt, clock.now())
    assert len(instagram.of(REFRESH)) == 1
    assert metric(REFRESH_FAILURES, channel="instagram") == failures_before + 1

    # Connecting again makes it usable.
    await connect_instagram(client, org, instagram)
    retry = await post_due(client, org, campaign, variant="mid")
    await tick(rt)
    assert (await get_item(client, org, retry["id"]))["status"] == "published"


async def _campaign(client: httpx.AsyncClient, org: Org, event: dict[str, Any]) -> dict[str, Any]:
    """A campaign for an event that is still ahead of the clock, created now."""
    response = await client.post(
        "/v1/campaigns",
        json={"event": {**event, "eventDate": "2027-06-01T19:30:00+01:00"}},
        headers=org.headers,
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_a_refresh_instagram_could_not_answer_is_counted_and_tried_again(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    clock: FakeClock,
    failures_before: float,
) -> None:
    await connect_instagram(client, org, instagram)
    clock.advance(UNTIL_REFRESH)
    instagram.fail(REFRESH, "service_unavailable")
    instagram.fail(REFRESH, "rate_limited")
    instagram.time_out(REFRESH, applied=False)

    for failures in (1, 2, 3):
        await oauth.refresh_due(rt, clock.now())
        connection = await instagram_connection(rt, org)
        # Instagram being down says nothing about the token: the connection stays usable.
        assert connection is not None and connection.status == "connected"
        assert metric(REFRESH_FAILURES, channel="instagram") == failures_before + failures
        # Tried again after a wait that grows, not at each tick (#63).
        await oauth.refresh_due(rt, clock.now())
        assert len(instagram.of(REFRESH)) == failures
        clock.advance(oauth.refresh_retry_seconds(failures))

    await oauth.refresh_due(rt, clock.now())
    connection = await instagram_connection(rt, org)
    assert connection is not None
    assert connection.expires_at == clock.now() + LIFETIME
    assert metric(REFRESH_FAILURES, channel="instagram") == failures_before + 3


async def test_an_adapter_refreshes_a_token_at_its_end(
    client: httpx.AsyncClient, org: Org, rt: Runtime, instagram: FakeInstagram, clock: FakeClock
) -> None:
    """The worker's refresh loop missed the token, and it has seconds left: the first use
    refreshes it instead of sending a token that is about to stop working."""
    await connect_instagram(client, org, instagram)
    stale = await _credentials(rt, org)
    clock.advance(LIFETIME - timedelta(seconds=30))

    connection, credentials = await oauth.fresh_credentials(rt, org.id, OAuthChannel.INSTAGRAM)

    assert credentials["access_token"] != stale["access_token"]
    assert credentials == await _credentials(rt, org)
    assert connection.expires_at == clock.now() + LIFETIME
    # A token with time left is used as it is.
    await oauth.fresh_credentials(rt, org.id, OAuthChannel.INSTAGRAM)
    assert len(instagram.of(REFRESH)) == 1


async def test_fresh_credentials_reports_a_connection_that_cannot_be_used(
    client: httpx.AsyncClient, org: Org, rt: Runtime, instagram: FakeInstagram, clock: FakeClock
) -> None:
    with pytest.raises(PermanentError) as missing:
        await oauth.fresh_credentials(rt, org.id, OAuthChannel.INSTAGRAM)
    assert missing.value.failure_code == "connection_missing"

    await connect_instagram(client, org, instagram)
    clock.advance(LIFETIME - timedelta(seconds=30))
    instagram.unreachable = True
    with pytest.raises(TransientError):
        await oauth.fresh_credentials(rt, org.id, OAuthChannel.INSTAGRAM)
    instagram.unreachable = False
    # An expired long-lived token cannot be refreshed: only connecting again helps.
    clock.advance(60)
    with pytest.raises(PermanentError) as expired:
        await oauth.fresh_credentials(rt, org.id, OAuthChannel.INSTAGRAM)
    assert expired.value.failure_code == "connection_expired"
    connection = await instagram_connection(rt, org)
    assert connection is not None and connection.status == "expired"


async def test_x_and_instagram_are_refreshed_independently(
    client: httpx.AsyncClient, org: Org, rt: Runtime, instagram: FakeInstagram, clock: FakeClock
) -> None:
    """An X connection (not configured here) is due too: its refresh fails without stopping
    Instagram's."""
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
    await connect_instagram(client, org, instagram)
    clock.advance(UNTIL_REFRESH)

    await oauth.refresh_due(rt, clock.now())

    connection = await instagram_connection(rt, org)
    assert connection is not None and connection.status == "connected"
    assert connection.expires_at == clock.now() + LIFETIME
