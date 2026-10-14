"""EV-9 — Secrets stay secret, on the Instagram channel.

The short-lived and long-lived access tokens, the app secret and the authorisation code are used
only in requests to Instagram. None of them appears in an API response, a log record, a stored
row, an audit entry or a host notification — including when Instagram rejects a token and echoes
it back, when an exchange or a refresh fails, or when Instagram does not answer (NFR-3). The
address that the callback sends the browser back to holds none of them either (FR-7).

Instagram documents two calls that carry the token (and, for one, the app secret) in the query
string: the long-lived exchange and the refresh. The HTTP client logs request URLs, so this
module also proves that those URLs are masked.
"""

import io
import logging
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
import structlog
from sqlalchemy import text
from tests.fakes.asset_store import FakeAssetStore
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.instagram import (
    APP_SECRET,
    CREATE,
    EXCHANGE,
    ME,
    PUBLISH,
    REFRESH,
    TOKEN,
    FakeInstagram,
    error_response,
)
from tests.fakes.promokit import FakePromoKit
from tests.helpers import Org
from tests.instagramming import (
    LONG_LIVED_SECONDS,
    connect_instagram,
    instagram_item,
    instagram_settings,
    instagram_transport,
    install_instagram_store,
)
from tests.scheduling import tick
from tests.xposting import result_of, state_of

from promotor import observability
from promotor.api.app import create_app
from promotor.channels import instagram as channel
from promotor.channels import registry
from promotor.channels.base import PermanentError, PublishedRef
from promotor.config import Settings
from promotor.connections import oauth, service
from promotor.db.models import Base
from promotor.runtime import Runtime
from promotor.schemas.enums import ChannelName, OAuthChannel
from promotor.webhooks import outbound

UNTIL_REFRESH = timedelta(seconds=LONG_LIVED_SECONDS - oauth.REFRESH_MARGIN_SECONDS)


# The host's page that the browser goes back to after the consent (architecture §13).
RETURN_ORIGIN = "https://host.example"
RETURN_URL = RETURN_ORIGIN + "/connections"


@pytest.fixture
def instagram(clock: FakeClock) -> FakeInstagram:
    return FakeInstagram(clock)


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return instagram_settings(settings).model_copy(update={"oauth_return_origins": [RETURN_ORIGIN]})


@pytest.fixture
def transport(
    promokit: FakePromoKit, host: FakeHost, instagram: FakeInstagram
) -> httpx.MockTransport:
    return instagram_transport(promokit, host, instagram)


@pytest.fixture
def store(rt: Runtime, instagram: FakeInstagram) -> FakeAssetStore:
    return install_instagram_store(rt, instagram)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(channel, "STATUS_POLL_INTERVAL_SECONDS", 0)


@pytest.fixture
def logs(settings: Settings) -> Iterator[io.StringIO]:
    """Everything the service logs — its own records and every library's — at DEBUG."""
    stream = io.StringIO()
    observability.configure_logging(settings, stream=stream)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    quietened = {name: logging.getLogger(name).level for name in ("httpx", "httpcore")}
    for name in quietened:
        logging.getLogger(name).setLevel(logging.DEBUG)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.INFO)
    yield stream
    root.handlers = []
    root.setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.NOTSET)
    for name, level in quietened.items():
        logging.getLogger(name).setLevel(level)
    structlog.reset_defaults()


class Recorder:
    """Collects every response the API returns: status line, headers and body."""

    def __init__(self, client: httpx.AsyncClient, org: Org) -> None:
        self.client = client
        self.org = org
        self.seen: list[str] = []
        # The return address that `connect` gives, if any (architecture §13).
        self.return_url: str | None = None

    async def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        kwargs.setdefault("headers", self.org.headers)
        response = await self.client.request(method, path, **kwargs)
        headers = "\n".join(f"{name}: {value}" for name, value in response.headers.items())
        self.seen.append(f"{response.status_code}\n{headers}\n{response.text}")
        return response

    async def start(self, return_url: str | None = None) -> str:
        body = {"return_url": return_url} if return_url is not None else None
        response = await self.request("POST", "/v1/connections/instagram/oauth/start", json=body)
        url: str = response.json()["authorization_url"]
        return url

    async def callback(self, state: str, code: str) -> httpx.Response:
        # Instagram's redirect: no API key.
        return await self.request(
            "GET",
            "/v1/connections/instagram/oauth/callback",
            params={"state": state, "code": code},
            headers={},
        )

    async def connect(self, instagram: FakeInstagram) -> str:
        """The whole round trip. Returns the authorisation code Instagram issued."""
        url = await self.start(self.return_url)
        code = instagram.authorize(url)
        response = await self.callback(state_of(url), code)
        assert result_of(response) == "connected", response.text
        return code

    async def look_around(self, item_id: str) -> None:
        """Every read that could show a connection, an item's failure or the audit trail."""
        await self.request("GET", "/v1/connections")
        await self.request("GET", f"/v1/items/{item_id}")
        await self.request("GET", "/v1/campaigns")
        await self.request("GET", "/v1/audit")


async def _stored_text(rt: Runtime) -> str:
    """Every row of every table, as text."""
    dump = []
    async with rt.sessionmaker() as session:
        for table in Base.metadata.sorted_tables:
            rows = await session.execute(text(f'SELECT * FROM "{table.name}"'))
            dump.extend(str(tuple(row)) for row in rows)
    return "\n".join(dump)


async def _post_due(recorder: Recorder, event: dict[str, Any], ref: str) -> str:
    """A new campaign whose Instagram announce post is approved and due now; returns its ID."""
    created = await recorder.request(
        "POST",
        "/v1/campaigns",
        json={"event": {**event, "host_event_ref": ref, "eventDate": "2027-06-01T19:30:00+01:00"}},
    )
    post = instagram_item(created.json())
    approved = await recorder.request(
        "POST",
        f"/v1/items/{post['id']}/approve",
        json={"content_hash": post["content_hash"], "facts_version": post["facts_version"]},
    )
    assert approved.status_code == 200, approved.text
    item_id: str = post["id"]
    scheduled = await recorder.request(
        "PUT", f"/v1/items/{item_id}/schedule", json={"publish_now": True}
    )
    assert scheduled.json()["status"] == "scheduled", scheduled.text
    return item_id


async def test_no_instagram_secret_appears_in_any_response_log_row_or_notification(
    logs: io.StringIO,
    rt: Runtime,
    org: Org,
    host: FakeHost,
    instagram: FakeInstagram,
    store: FakeAssetStore,
    clock: FakeClock,
    event: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    codes: list[str] = []
    transport = httpx.ASGITransport(app=create_app(rt), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        recorder = Recorder(client, org)

        # 1. Round trips that fail: a bad state, a code Instagram refuses, Instagram down,
        #    the long-lived exchange refused and unanswered, the account not named, and a
        #    personal account — each after Instagram issued one token or more.
        await recorder.start(RETURN_URL)
        await recorder.callback("no-such-state-0123456789abcdef", "a-code-0123456789abcdef")
        url = await recorder.start(RETURN_URL)
        codes.append("a-code-instagram-never-issued-0123456789")
        await recorder.callback(state_of(url), codes[-1])
        url = await recorder.start(RETURN_URL)
        codes.append(instagram.authorize(url))
        instagram.unreachable = True
        await recorder.callback(state_of(url), codes[-1])
        instagram.unreachable = False
        for operation, error in ((EXCHANGE, "token_invalid"), (ME, "service_unavailable")):
            url = await recorder.start(RETURN_URL)
            codes.append(instagram.authorize(url))
            instagram.fail(operation, error)
            await recorder.callback(state_of(url), codes[-1])
        for operation in (TOKEN, EXCHANGE):
            url = await recorder.start(RETURN_URL)
            codes.append(instagram.authorize(url))
            instagram.time_out(operation, applied=True)
            await recorder.callback(state_of(url), codes[-1])
        url = await recorder.start(RETURN_URL)
        codes.append(instagram.authorize(url))
        instagram.account["account_type"] = "Personal"
        await recorder.callback(state_of(url), codes[-1])
        instagram.account["account_type"] = "Business"

        # 2. Connect, and a post that succeeds.
        codes.append(await recorder.connect(instagram))
        sent = await _post_due(recorder, event, "evt-9001")
        await tick(rt)
        await recorder.look_around(sent)

        # 3. Refusals and passing errors.
        refused = await _post_due(recorder, event, "evt-9002")
        instagram.fail(CREATE, "permission_denied")
        await tick(rt)
        await recorder.look_around(refused)
        retried = await _post_due(recorder, event, "evt-9003")
        instagram.fail(PUBLISH, "publishing_limit")
        await tick(rt)
        clock.advance(30)
        await tick(rt)
        await recorder.look_around(retried)

        # 4. No answer at all: the outcome is unknown, logged with a traceback, then recovered.
        hung = await _post_due(recorder, event, "evt-9004")
        instagram.time_out(PUBLISH, applied=True)
        await tick(rt)
        await recorder.look_around(hung)
        clock.advance(rt.settings.publishing_timeout_seconds + 1)
        await tick(rt)

        # 5. Refreshes: one that works, one Instagram cannot answer, one it refuses — echoing
        #    the token back in its error.
        clock.advance(UNTIL_REFRESH)
        await oauth.refresh_due(rt, clock.now())
        clock.advance(UNTIL_REFRESH)
        instagram.time_out(REFRESH, applied=False)
        await oauth.refresh_due(rt, clock.now())
        clock.advance(oauth.refresh_retry_seconds(1))
        refused_token = instagram.issued_tokens[-1]
        instagram.respond(REFRESH, error_response("token_invalid", f" (token {refused_token})"))
        await oauth.refresh_due(rt, clock.now())
        expired = await _post_due(recorder, event, "evt-9005")
        await tick(rt)
        await recorder.look_around(expired)

        # 6. Connect again; Instagram then rejects the token, echoing it back in its error.
        codes.append(await recorder.connect(instagram))
        adapter = registry.get_adapter(rt, ChannelName.INSTAGRAM)
        await adapter.fetch_metrics(
            PublishedRef(
                item_id=org.id,
                organisation_id=org.id,
                ref=instagram.posts[0]["id"],
                url=None,
                published_at=clock.now(),
            )
        )
        instagram.echo_rejected_token = True
        instagram.revoke_access()
        rejected = await _post_due(recorder, event, "evt-9006")
        await tick(rt)
        await recorder.look_around(rejected)

        # 7. Connect once more, back to the host's return address, then disconnect.
        recorder.return_url = RETURN_URL
        codes.append(await recorder.connect(instagram))
        await outbound.deliver_due(rt, clock.now())
        await recorder.request("DELETE", "/v1/connections/instagram")
        await recorder.look_around(sent)
        await recorder.request("GET", "/openapi.json")

    responses = "\n".join(recorder.seen)
    log_output = logs.getvalue() + "".join(capsys.readouterr())
    stored = await _stored_text(rt)
    notified = "\n".join(delivery.raw.decode() for delivery in host.deliveries)

    # The flow really ran: tokens and the app secret reached Instagram — in headers, forms and
    # query strings — items published, failed and were retried, tokens were refreshed and
    # refused, and all of it was logged.
    bearers = {call.headers.get("authorization", "") for call in instagram.calls}
    assert len({b for b in bearers if b.startswith("Bearer ")}) >= 3
    assert all(call.query["client_secret"] == APP_SECRET for call in instagram.of(EXCHANGE))
    assert len(instagram.of(EXCHANGE)) >= 5 and len(instagram.of(REFRESH)) == 3
    assert len(instagram.posts) == 3
    assert '"failure_code":"connection_expired"' in responses
    assert '"failure_code":"channel_error"' in responses
    # A state promo-tor does not know gets the page; a known one goes back to the host.
    assert '<code id="result">oauth_state_invalid</code>' in responses
    assert f"location: {RETURN_URL}?channel=instagram&result=oauth_exchange_failed" in responses
    assert (
        f"location: {RETURN_URL}?channel=instagram&result=oauth_provider_unavailable" in responses
    )
    assert f"location: {RETURN_URL}?channel=instagram&result=connected" in responses
    assert '<code id="result">connected</code>' in responses
    assert "result=instagram_account_not_professional" in responses
    assert "connect Instagram again" in responses
    for event_name in (
        "oauth_started",
        "oauth_exchange_rejected",
        "oauth_provider_unavailable",
        "instagram_account_not_professional",
        "instagram_account_accepted",
        "connection_saved",
        "instagram_container_created",
        "instagram_post_published",
        "instagram_post_found",
        "item_published",
        "item_failed",
        "publish_retry",
        "publish_outcome_unknown",
        "token_refreshed",
        "token_refresh_failed",
        "connection_unusable",
        "connection_disconnected",
    ):
        assert f'"event": "{event_name}"' in log_output, event_name
    assert "INSERT INTO connections" in log_output
    assert "ReadTimeout" in log_output
    # The HTTP client logged the two calls that carry secrets in the URL.
    assert "graph.instagram.com/access_token?" in log_output
    assert "graph.instagram.com/refresh_access_token?" in log_output
    assert host.of_type("item.failed") and host.of_type("item.published")
    assert "connection.expired" in stored

    secrets: dict[str, str] = {"app secret": APP_SECRET}
    secrets.update({f"token {n}": token for n, token in enumerate(instagram.issued_tokens)})
    secrets.update({f"authorisation code {n}": code for n, code in enumerate(codes)})
    assert len(instagram.issued_tokens) >= 14

    for name, secret in secrets.items():
        assert secret not in responses, f"{name} appears in a response"
        assert secret not in log_output, f"{name} appears in a log record"
        assert secret not in stored, f"{name} is stored in plain text"
        assert secret not in notified, f"{name} appears in a host notification"
        # Not even in part: nothing carries the secret's distinctive tail.
        assert secret[-12:] not in responses + log_output + stored + notified, name
    assert "Bearer IG" not in log_output
    assert "client_secret=igs_" not in log_output
    assert "access_token=IG" not in log_output


async def test_the_stored_ciphertext_is_never_returned_either(
    client: httpx.AsyncClient, org: Org, rt: Runtime, instagram: FakeInstagram
) -> None:
    connected = await connect_instagram(client, org, instagram)
    listed = await client.get("/v1/connections", headers=org.headers)
    audit = await client.get("/v1/audit", headers=org.headers)
    async with rt.sessionmaker() as session:
        ciphertext = (
            await session.execute(text("SELECT credentials_enc FROM connections"))
        ).scalar_one()

    for response_text in (str(connected), listed.text, audit.text):
        assert ciphertext not in response_text
        assert APP_SECRET not in response_text
        for token in instagram.issued_tokens:
            assert token not in response_text
    # A connection is described by these fields and no others.
    assert set(connected) == {
        "channel", "status", "account_ref", "scopes", "settings", "expires_at", "created_at",
        "updated_at",
    }  # fmt: skip
    # The non-secret settings name the account and nothing else.
    assert set(connected["settings"]) == {"user_id", "username", "account_type"}


async def test_the_start_response_never_carries_the_app_secret(
    client: httpx.AsyncClient, org: Org, rt: Runtime
) -> None:
    response = await client.post("/v1/connections/instagram/oauth/start", headers=org.headers)

    assert set(response.json()) == {"authorization_url", "expires_at"}
    assert APP_SECRET not in response.text
    # The secret authenticates the exchange, server to server: it is never in the URL the
    # user's browser follows.
    assert "client_secret" not in response.text


async def test_an_unexpected_error_in_the_callback_does_not_leak_the_tokens(
    logs: io.StringIO,
    rt: Runtime,
    org: Org,
    instagram: FakeInstagram,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(*args: Any, credentials: dict[str, Any], **kwargs: Any) -> None:
        raise RuntimeError(f"could not store {credentials}")

    monkeypatch.setattr(service, "save_connection", boom)
    transport = httpx.ASGITransport(app=create_app(rt), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        started = await client.post("/v1/connections/instagram/oauth/start", headers=org.headers)
        url = started.json()["authorization_url"]
        code = instagram.authorize(url)
        response = await client.get(
            "/v1/connections/instagram/oauth/callback",
            params={"state": state_of(url), "code": code},
        )

    assert response.status_code == 500
    assert response.json() == {"error": "internal_error", "details": None}
    output = logs.getvalue()
    assert "unhandled_error" in output and "could not store" in output
    assert len(instagram.issued_tokens) == 2
    for secret in (*instagram.issued_tokens, code, APP_SECRET):
        assert secret not in output


async def test_a_rejected_token_echoed_by_instagram_is_not_in_the_failure(
    client: httpx.AsyncClient, org: Org, rt: Runtime, instagram: FakeInstagram
) -> None:
    await connect_instagram(client, org, instagram)
    token = instagram.issued_tokens[-1]
    instagram.echo_rejected_token = True
    instagram.revoke_access()
    adapter = registry.get_adapter(rt, ChannelName.INSTAGRAM)

    with pytest.raises(PermanentError) as rejected:
        await adapter.fetch_metrics(
            PublishedRef(
                item_id=org.id,
                organisation_id=org.id,
                ref="17920238422030506",
                url=None,
                published_at=rt.clock.now(),
            )
        )

    assert token not in str(rejected.value)
    assert str(rejected.value) == (
        "instagram rejected the access token (400 OAuthException (code 190/463)); "
        "connect Instagram again"
    )


async def test_a_token_read_back_from_the_store_is_masked_in_a_fresh_process(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    instagram: FakeInstagram,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker never saw the OAuth callback: it learns the token by decrypting it, and from
    that moment masks it."""
    await connect_instagram(client, org, instagram)
    access_token = instagram.issued_tokens[-1]
    monkeypatch.setattr(observability, "_known_secrets", set())
    assert access_token in observability.redact_text(f"sent {access_token}")

    await oauth.fresh_credentials(rt, org.id, OAuthChannel.INSTAGRAM)
    assert access_token not in observability.redact_text(f"sent {access_token}")
