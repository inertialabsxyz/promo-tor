"""EV-9 — Secrets stay secret, on the email channel.

The Resend API key is given to promo-tor once, stored encrypted, and used only in the
`Authorization` header of requests to Resend. It never appears in an API response, a log record,
a stored row, an audit entry or a host notification — including when Resend rejects it, echoes
it back in an error, or does not answer (NFR-3).
"""

import io
import logging
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import structlog
from sqlalchemy import text
from tests.emailing import FROM_ADDRESS, resend_transport
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.promokit import FakePromoKit
from tests.fakes.resend import CREATE, SEND, FakeResend, error_response
from tests.helpers import Org, find_item
from tests.scheduling import tick

from promotor import observability
from promotor.api.app import create_app
from promotor.channels import registry
from promotor.channels.base import PublishedRef
from promotor.config import Settings
from promotor.db.models import Base
from promotor.runtime import Runtime
from promotor.schemas.enums import ChannelName
from promotor.webhooks import outbound

# Made up. Two keys, so a replaced key is covered as well as a current one.
GOOD_KEY = "re_live_8Hq2Lw5Zr9Tn3Xc7Vb1Mk4Jd"
BAD_KEY = "re_live_Q7w3E9r1T5y2U8i4O6p0AsDf"
KEYS = {"working Resend key": GOOD_KEY, "rejected Resend key": BAD_KEY}


@pytest.fixture
def resend() -> FakeResend:
    fake = FakeResend()
    fake.api_keys = {GOOD_KEY}
    return fake


@pytest.fixture
def transport(promokit: FakePromoKit, host: FakeHost, resend: FakeResend) -> httpx.MockTransport:
    return resend_transport(promokit, host, resend)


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

    async def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        response = await self.client.request(method, path, headers=self.org.headers, **kwargs)
        headers = "\n".join(f"{name}: {value}" for name, value in response.headers.items())
        self.seen.append(f"{response.status_code}\n{headers}\n{response.text}")
        return response

    async def connect(self, api_key: str, from_address: Any = FROM_ADDRESS, **extra: Any) -> None:
        await self.request(
            "PUT",
            "/v1/connections/email",
            json={"api_key": api_key, "from_address": from_address, **extra},
        )

    async def look_around(self, item_id: str) -> None:
        """Every read that could show a connection, an item's failure or the audit trail."""
        await self.request("GET", "/v1/connections")
        await self.request("GET", f"/v1/items/{item_id}")
        await self.request("GET", "/v1/campaigns")
        await self.request("GET", "/v1/audit")


def _echoing(error: str, key: str) -> httpx.Response:
    """A recorded Resend error whose message repeats the key it was sent."""
    return error_response(error, f" (key {key})")


async def _stored_text(rt: Runtime) -> str:
    """Every row of every table, as text."""
    dump = []
    async with rt.sessionmaker() as session:
        for table in Base.metadata.sorted_tables:
            rows = await session.execute(text(f'SELECT * FROM "{table.name}"'))
            dump.extend(str(tuple(row)) for row in rows)
    return "\n".join(dump)


async def _email_due(recorder: Recorder, event: dict[str, Any], ref: str) -> str:
    """A new campaign whose email is approved and due now; returns the email's ID."""
    created = await recorder.request(
        "POST",
        "/v1/campaigns",
        json={"event": {**event, "host_event_ref": ref}, "email_list_id": "aud_123"},
    )
    email = find_item(created.json(), "email")
    await recorder.request(
        "POST",
        f"/v1/items/{email['id']}/approve",
        json={"content_hash": email["content_hash"], "facts_version": email["facts_version"]},
    )
    await recorder.request("PUT", f"/v1/items/{email['id']}/schedule", json={"publish_now": True})
    item_id: str = email["id"]
    return item_id


async def test_the_resend_key_never_appears_in_any_response_log_row_or_notification(
    logs: io.StringIO,
    rt: Runtime,
    org: Org,
    host: FakeHost,
    resend: FakeResend,
    clock: FakeClock,
    event: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    transport = httpx.ASGITransport(app=create_app(rt), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        recorder = Recorder(client, org)

        # Connect requests that are refused, each carrying a key.
        await recorder.connect(GOOD_KEY, from_address=5)
        await recorder.connect(GOOD_KEY, from_address="not an address")
        await recorder.connect(GOOD_KEY, token=GOOD_KEY)

        # 1. A key Resend rejects, echoing it back in its error.
        await recorder.connect(BAD_KEY)
        rejected = await _email_due(recorder, event, "evt-9001")
        resend.echo_rejected_key = True
        await tick(rt)
        await recorder.look_around(rejected)

        # 2. A working key: a send that succeeds.
        await recorder.connect(GOOD_KEY)
        sent = await _email_due(recorder, event, "evt-9002")
        await tick(rt)
        await recorder.look_around(sent)

        # 3. Refusals and passing errors whose message repeats the key.
        refused = await _email_due(recorder, event, "evt-9003")
        resend.respond(CREATE, _echoing("domain_not_verified", GOOD_KEY))
        await tick(rt)
        await recorder.look_around(refused)

        retried = await _email_due(recorder, event, "evt-9004")
        resend.respond(SEND, _echoing("application_error", GOOD_KEY))
        await tick(rt)
        await recorder.look_around(retried)
        clock.advance(30)
        await tick(rt)

        # 4. No answer at all: the outcome is unknown, logged with a traceback, then recovered.
        hung = await _email_due(recorder, event, "evt-9005")
        resend.time_out(SEND, applied=True)
        await tick(rt)
        await recorder.look_around(hung)
        clock.advance(rt.settings.publishing_timeout_seconds + 1)
        await tick(rt)

        # 5. Resend unreachable, and metrics.
        down = await _email_due(recorder, event, "evt-9006")
        resend.unreachable = True
        await tick(rt)
        resend.unreachable = False
        await recorder.look_around(down)
        adapter = registry.get_adapter(rt, ChannelName.EMAIL)
        await adapter.fetch_metrics(
            PublishedRef(
                item_id=org.id,
                organisation_id=org.id,
                ref=resend.deliveries[0]["id"],
                url=None,
                published_at=clock.now(),
            )
        )

        # 6. Disconnect.
        await outbound.deliver_due(rt, clock.now())
        await recorder.request("DELETE", "/v1/connections/email")
        await recorder.look_around(sent)
        await recorder.request("GET", "/openapi.json")

    responses = "\n".join(recorder.seen)
    log_output = logs.getvalue() + "".join(capsys.readouterr())
    stored = await _stored_text(rt)
    notified = "\n".join(delivery.raw.decode() for delivery in host.deliveries)

    # The flow really ran: both keys reached Resend, items failed, retried and published, and
    # all of it was logged.
    used = {call.headers["authorization"] for call in resend.calls}
    assert used == {f"Bearer {GOOD_KEY}", f"Bearer {BAD_KEY}"}
    assert '"failure_code":"connection_expired"' in responses
    assert '"failure_code":"channel_error"' in responses
    assert "domain is not verified" in responses
    assert "connect email again" in responses
    for event_name in (
        "connection_saved",
        "connection_unusable",
        "item_failed",
        "publish_retry",
        "publish_outcome_unknown",
        "email_broadcast_sent",
        "item_published",
        "connection_disconnected",
    ):
        assert f'"event": "{event_name}"' in log_output, event_name
    assert "INSERT INTO connections" in log_output
    assert "ReadTimeout" in log_output
    assert host.of_type("item.failed") and host.of_type("item.published")
    assert "connection.expired" in stored
    assert "domain is not verified" in stored

    for name, key in KEYS.items():
        assert key not in responses, f"{name} appears in a response"
        assert key not in log_output, f"{name} appears in a log record"
        assert key not in stored, f"{name} is stored in plain text"
        assert key not in notified, f"{name} appears in a host notification"
        # Not even in part: no response or log line carries the key's distinctive tail.
        assert key[-12:] not in responses + log_output + stored + notified, name
    assert "Bearer re_" not in log_output


async def test_the_stored_ciphertext_is_never_returned_either(
    client: httpx.AsyncClient, org: Org, rt: Runtime
) -> None:
    connected = await client.put(
        "/v1/connections/email",
        json={"api_key": GOOD_KEY, "from_address": FROM_ADDRESS},
        headers=org.headers,
    )
    listed = await client.get("/v1/connections", headers=org.headers)
    audit = await client.get("/v1/audit", headers=org.headers)
    async with rt.sessionmaker() as session:
        ciphertext = (
            await session.execute(text("SELECT credentials_enc FROM connections"))
        ).scalar_one()

    assert GOOD_KEY not in ciphertext
    for response in (connected, listed, audit):
        assert response.status_code == 200
        assert ciphertext not in response.text
        assert GOOD_KEY not in response.text
    # A connection is described by these fields and no others.
    assert set(listed.json()["connections"][0]) == {
        "channel", "status", "account_ref", "scopes", "settings", "expires_at", "created_at",
        "updated_at",
    }  # fmt: skip


async def test_an_unexpected_error_while_connecting_does_not_leak_the_key(
    logs: io.StringIO, rt: Runtime, org: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    from promotor.connections import service

    async def boom(*args: Any, credentials: dict[str, Any], **kwargs: Any) -> None:
        raise RuntimeError(f"could not store {credentials}")

    monkeypatch.setattr(service, "save_connection", boom)
    transport = httpx.ASGITransport(app=create_app(rt), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.put(
            "/v1/connections/email",
            json={"api_key": GOOD_KEY, "from_address": FROM_ADDRESS},
            headers=org.headers,
        )

    assert response.status_code == 500
    assert response.json() == {"error": "internal_error", "details": None}
    output = logs.getvalue()
    assert "unhandled_error" in output and "could not store" in output
    assert GOOD_KEY not in output


async def test_a_key_read_back_from_the_store_is_masked_in_a_fresh_process(
    client: httpx.AsyncClient, org: Org, rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker never saw the connect request: it learns the key by decrypting it, and from
    that moment masks it."""
    from promotor.connections import service
    from promotor.schemas.enums import ConnectionChannel

    key = "re_live_N5b8V2c6X0z4L7k1J3h9GfDs"
    await client.put(
        "/v1/connections/email",
        json={"api_key": key, "from_address": FROM_ADDRESS},
        headers=org.headers,
    )
    monkeypatch.setattr(observability, "_known_secrets", set())
    assert key in observability.redact_text(f"sent {key}")

    async with rt.sessionmaker() as session:
        await service.load_credentials(rt, session, org.id, ConnectionChannel.EMAIL)
    assert key not in observability.redact_text(f"sent {key}")
