"""EV-9 — Secrets stay secret, on the X channel.

The access and refresh tokens, the app's client secret, the PKCE verifier and the authorisation
code are used only in requests to X. None of them appears in an API response, a log record, a
stored row, an audit entry or a host notification — including when X rejects a token and echoes
it back, when an exchange or a refresh fails, or when X does not answer (NFR-3). The address
that the callback sends the browser back to holds none of them either (FR-7).
"""

import base64
import io
import logging
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
import structlog
from sqlalchemy import select, text
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.promokit import FakePromoKit
from tests.fakes.x import CLIENT_ID, CLIENT_SECRET, CREATE, TOKEN, FakeX, error_response
from tests.helpers import Org
from tests.scheduling import tick
from tests.xposting import connect_x, result_of, state_of, x_item, x_settings, x_transport

from promotor import observability
from promotor.api.app import create_app
from promotor.channels import registry
from promotor.channels.base import PublishedRef
from promotor.config import Settings
from promotor.connections import crypto, oauth, service
from promotor.db.models import Base, OAuthState
from promotor.runtime import Runtime
from promotor.schemas.enums import ChannelName, OAuthChannel
from promotor.webhooks import outbound

# The host's page that the browser goes back to after the consent (architecture §13).
RETURN_ORIGIN = "https://host.example"
RETURN_URL = RETURN_ORIGIN + "/connections"


@pytest.fixture
def x(clock: FakeClock) -> FakeX:
    return FakeX(clock)


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return x_settings(settings).model_copy(update={"oauth_return_origins": [RETURN_ORIGIN]})


@pytest.fixture
def transport(promokit: FakePromoKit, host: FakeHost, x: FakeX) -> httpx.MockTransport:
    return x_transport(promokit, host, x)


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
        response = await self.request("POST", "/v1/connections/x/oauth/start", json=body)
        url: str = response.json()["authorization_url"]
        return url

    async def callback(self, state: str, code: str) -> httpx.Response:
        # X's redirect: no API key.
        return await self.request(
            "GET",
            "/v1/connections/x/oauth/callback",
            params={"state": state, "code": code},
            headers={},
        )

    async def connect(self, x: FakeX) -> str:
        """The whole round trip. Returns the authorisation code X issued."""
        url = await self.start(self.return_url)
        code = x.authorize(url)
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


async def _pending_verifiers(rt: Runtime) -> list[str]:
    """The verifiers of the round trips nobody finished, read from the store."""
    async with rt.sessionmaker() as session:
        states = (await session.scalars(select(OAuthState))).all()
    return [
        crypto.decrypt_credentials(rt.settings, state.verifier_enc)["verifier"]
        for state in states
        if state.verifier_enc
    ]


async def _post_due(recorder: Recorder, event: dict[str, Any], ref: str) -> str:
    """A new campaign whose X announce post is approved, and so due now; returns its ID."""
    created = await recorder.request(
        "POST", "/v1/campaigns", json={"event": {**event, "host_event_ref": ref}}
    )
    post = x_item(created.json())
    approved = await recorder.request(
        "POST",
        f"/v1/items/{post['id']}/approve",
        json={"content_hash": post["content_hash"], "facts_version": post["facts_version"]},
    )
    assert approved.json()["status"] == "scheduled", approved.text
    item_id: str = post["id"]
    return item_id


async def test_no_x_secret_appears_in_any_response_log_row_or_notification(
    logs: io.StringIO,
    rt: Runtime,
    org: Org,
    host: FakeHost,
    x: FakeX,
    clock: FakeClock,
    event: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    codes: list[str] = []
    transport = httpx.ASGITransport(app=create_app(rt), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        recorder = Recorder(client, org)

        # 1. Round trips that fail: a bad state, a code X refuses, X down, X not naming the
        #    account after it issued tokens — and one nobody finishes.
        await recorder.start(RETURN_URL)
        await recorder.callback("no-such-state-0123456789abcdef", "a-code-0123456789abcdef")
        url = await recorder.start(RETURN_URL)
        codes.append("a-code-x-never-issued-0123456789")
        await recorder.callback(state_of(url), codes[-1])
        url = await recorder.start(RETURN_URL)
        codes.append(x.authorize(url))
        x.unreachable = True
        await recorder.callback(state_of(url), codes[-1])
        x.unreachable = False
        url = await recorder.start(RETURN_URL)
        codes.append(x.authorize(url))
        x.fail("me", "service_unavailable")
        await recorder.callback(state_of(url), codes[-1])
        url = await recorder.start(RETURN_URL)
        codes.append(x.authorize(url))
        x.time_out(TOKEN, applied=True)
        await recorder.callback(state_of(url), codes[-1])
        pending = await _pending_verifiers(rt)

        # 2. Connect, and a post that succeeds.
        codes.append(await recorder.connect(x))
        sent = await _post_due(recorder, event, "evt-9001")
        await tick(rt)
        await recorder.look_around(sent)

        # 3. Refusals and passing errors.
        refused = await _post_due(recorder, event, "evt-9002")
        x.fail(CREATE, "client_forbidden")
        await tick(rt)
        await recorder.look_around(refused)
        retried = await _post_due(recorder, event, "evt-9003")
        x.fail(CREATE, "rate_limited")
        await tick(rt)
        clock.advance(30)
        await tick(rt)
        await recorder.look_around(retried)

        # 4. No answer at all: the outcome is unknown, logged with a traceback, then recovered.
        hung = await _post_due(recorder, event, "evt-9004")
        x.time_out(CREATE, applied=True)
        await tick(rt)
        await recorder.look_around(hung)
        clock.advance(rt.settings.publishing_timeout_seconds + 1)
        await tick(rt)

        # 5. Refreshes: one that works, one X cannot answer, one where X refuses the client,
        #    one X refuses.
        clock.advance(timedelta(hours=1, minutes=50))
        await oauth.refresh_due(rt, clock.now())
        clock.advance(timedelta(hours=1, minutes=50))
        x.time_out(TOKEN, applied=False)
        await oauth.refresh_due(rt, clock.now())
        clock.advance(oauth.refresh_retry_seconds(1))
        x.respond(TOKEN, error_response("client_invalid"))
        await oauth.refresh_due(rt, clock.now())
        clock.advance(oauth.refresh_retry_seconds(2))
        x.respond(TOKEN, error_response("token_invalid"))
        await oauth.refresh_due(rt, clock.now())
        expired = await _post_due(recorder, event, "evt-9005")
        await tick(rt)
        await recorder.look_around(expired)

        # 6. Connect again; X then rejects the token, echoing it back in its error.
        codes.append(await recorder.connect(x))
        adapter = registry.get_adapter(rt, ChannelName.X)
        await adapter.fetch_metrics(
            PublishedRef(
                item_id=org.id,
                organisation_id=org.id,
                ref=x.posts[0]["id"],
                url=None,
                published_at=clock.now(),
            )
        )
        x.echo_rejected_token = True
        x.revoke_access()
        rejected = await _post_due(recorder, event, "evt-9006")
        await tick(rt)
        await recorder.look_around(rejected)

        # 7. Connect once more, back to the host's return address, then disconnect.
        recorder.return_url = RETURN_URL
        codes.append(await recorder.connect(x))
        await outbound.deliver_due(rt, clock.now())
        await recorder.request("DELETE", "/v1/connections/x")
        await recorder.look_around(sent)
        await recorder.request("GET", "/openapi.json")

    responses = "\n".join(recorder.seen)
    log_output = logs.getvalue() + "".join(capsys.readouterr())
    stored = await _stored_text(rt)
    notified = "\n".join(delivery.raw.decode() for delivery in host.deliveries)

    # The flow really ran: tokens reached X, items published, failed and were retried, tokens
    # were refreshed and refused, and all of it was logged.
    bearers = {call.headers.get("authorization", "") for call in x.calls}
    assert len({b for b in bearers if b.startswith("Bearer ")}) >= 3
    assert len(x.posts) == 3
    assert '"failure_code":"connection_expired"' in responses
    assert '"failure_code":"channel_error"' in responses
    # A state promo-tor does not know gets the page; a known one goes back to the host.
    assert '<code id="result">oauth_state_invalid</code>' in responses
    assert f"location: {RETURN_URL}?channel=x&result=oauth_exchange_failed" in responses
    assert f"location: {RETURN_URL}?channel=x&result=oauth_provider_unavailable" in responses
    assert f"location: {RETURN_URL}?channel=x&result=connected" in responses
    assert '<code id="result">connected</code>' in responses
    assert "could not be refreshed; connect it again" in responses
    for event_name in (
        "oauth_started",
        "oauth_exchange_rejected",
        "oauth_provider_unavailable",
        "connection_saved",
        "x_post_created",
        "x_post_found",
        "item_published",
        "item_failed",
        "publish_retry",
        "publish_outcome_unknown",
        "token_refreshed",
        "token_refresh_failed",
        "token_refresh_client_rejected",
        "connection_unusable",
        "connection_disconnected",
    ):
        assert f'"event": "{event_name}"' in log_output, event_name
    assert "INSERT INTO connections" in log_output
    assert "INSERT INTO oauth_states" in log_output
    assert "ReadTimeout" in log_output
    assert host.of_type("item.failed") and host.of_type("item.published")
    # The host is told that the connection cannot be used, with no credential (#63).
    assert host.of_type("connection.unusable")
    assert "connection.expired" in stored

    verifiers = pending + [
        call.body["code_verifier"]
        for call in x.of(TOKEN)
        if call.body and "code_verifier" in call.body
    ]
    basic = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    secrets: dict[str, str] = {"client secret": CLIENT_SECRET, "client credentials": basic}
    secrets.update({f"token {n}": token for n, token in enumerate(x.issued_tokens)})
    secrets.update({f"PKCE verifier {n}": verifier for n, verifier in enumerate(verifiers)})
    secrets.update({f"authorisation code {n}": code for n, code in enumerate(codes)})
    assert len(x.issued_tokens) >= 10 and len(verifiers) >= 7

    for name, secret in secrets.items():
        assert secret not in responses, f"{name} appears in a response"
        assert secret not in log_output, f"{name} appears in a log record"
        assert secret not in stored, f"{name} is stored in plain text"
        assert secret not in notified, f"{name} appears in a host notification"
        # Not even in part: nothing carries the secret's distinctive tail.
        assert secret[-12:] not in responses + log_output + stored + notified, name
    assert "Bearer at" not in log_output
    assert "Basic " not in log_output


async def test_the_stored_ciphertext_is_never_returned_either(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX
) -> None:
    connected = await connect_x(client, org, x)
    listed = await client.get("/v1/connections", headers=org.headers)
    audit = await client.get("/v1/audit", headers=org.headers)
    async with rt.sessionmaker() as session:
        ciphertext = (
            await session.execute(text("SELECT credentials_enc FROM connections"))
        ).scalar_one()

    for response_text in (str(connected), listed.text, audit.text):
        assert ciphertext not in response_text
        for token in x.issued_tokens:
            assert token not in response_text
    # A connection is described by these fields and no others.
    assert set(connected) == {
        "channel", "status", "account_ref", "scopes", "settings", "expires_at", "created_at",
        "updated_at",
    }  # fmt: skip
    # The non-secret settings name the account and nothing else.
    assert connected["settings"] == {"user_id": "2244994945", "username": "thecentre"}


async def test_the_start_response_gives_the_challenge_never_the_verifier_or_the_secret(
    client: httpx.AsyncClient, org: Org, rt: Runtime
) -> None:
    response = await client.post("/v1/connections/x/oauth/start", headers=org.headers)
    [verifier] = await _pending_verifiers(rt)

    assert set(response.json()) == {"authorization_url", "expires_at"}
    assert verifier not in response.text
    assert CLIENT_SECRET not in response.text
    assert oauth.pkce_challenge(verifier) in response.text
    async with rt.sessionmaker() as session:
        row = (await session.execute(text("SELECT * FROM oauth_states"))).one()
    assert verifier not in str(tuple(row))


async def test_an_unexpected_error_in_the_callback_does_not_leak_the_tokens(
    logs: io.StringIO, rt: Runtime, org: Org, x: FakeX, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*args: Any, credentials: dict[str, Any], **kwargs: Any) -> None:
        raise RuntimeError(f"could not store {credentials}")

    monkeypatch.setattr(service, "save_connection", boom)
    transport = httpx.ASGITransport(app=create_app(rt), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        started = await client.post("/v1/connections/x/oauth/start", headers=org.headers)
        url = started.json()["authorization_url"]
        code = x.authorize(url)
        response = await client.get(
            "/v1/connections/x/oauth/callback", params={"state": state_of(url), "code": code}
        )

    assert response.status_code == 500
    assert response.json() == {"error": "internal_error", "details": None}
    output = logs.getvalue()
    assert "unhandled_error" in output and "could not store" in output
    assert len(x.issued_tokens) == 2
    for secret in (*x.issued_tokens, code):
        assert secret not in output


async def test_tokens_read_back_from_the_store_are_masked_in_a_fresh_process(
    client: httpx.AsyncClient, org: Org, rt: Runtime, x: FakeX, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker never saw the OAuth callback: it learns the tokens by decrypting them, and
    from that moment masks them."""
    await connect_x(client, org, x)
    access_token, refresh_token = x.issued_tokens
    monkeypatch.setattr(observability, "_known_secrets", set())
    assert access_token in observability.redact_text(f"sent {access_token}")

    await oauth.fresh_credentials(rt, org.id, OAuthChannel.X)
    for token in (access_token, refresh_token):
        assert token not in observability.redact_text(f"sent {token}")
