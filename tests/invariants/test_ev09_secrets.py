"""EV-9 — Secrets stay secret.

Channel tokens and provider keys never appear in API responses or logs (NFR-3). In this phase the
secrets are API keys, webhook signing secrets, the promo-kit key and the encryption keys; each
later channel adds its own module (`test_ev09_<channel>.py`) for its credentials.
"""

import io
import json
import logging
import re
from collections.abc import Iterator
from typing import Any, get_args

import httpx
import pytest
import structlog
from pydantic import BaseModel
from sqlalchemy import select, text
from tests.fakes import host as fake_host
from tests.fakes import promokit as fake_promokit
from tests.fakes.host import FakeHost
from tests.helpers import Org, find_item

from promotor import admin, auth, observability, schemas
from promotor.api.app import create_app
from promotor.config import Settings
from promotor.db.models import ApiKey, Base, Organisation
from promotor.db.session import session_scope
from promotor.runtime import Runtime
from promotor.webhooks import outbound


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


CREDENTIAL_NAME = re.compile(r"secret|token|password|credential|verifier|key", re.IGNORECASE)


class Recorder:
    """Collects every response the API returns: status line, headers and body."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.seen: list[str] = []

    async def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        response = await self.client.request(method, path, **kwargs)
        headers = "\n".join(f"{name}: {value}" for name, value in response.headers.items())
        self.seen.append(f"{response.status_code}\n{headers}\n{response.text}")
        return response


async def _exercise_the_api(
    recorder: Recorder, rt: Runtime, org: Org, host: FakeHost, event: dict[str, Any]
) -> None:
    """One pass over everything this phase does, including the ways it fails."""
    created = await recorder.request(
        "POST",
        "/v1/campaigns",
        json={"event": event, "email_list_id": "aud_1"},
        headers=org.headers,
    )
    campaign = created.json()
    email = find_item(campaign, "email")
    await recorder.request("GET", "/v1/campaigns", headers=org.headers)
    await recorder.request("GET", f"/v1/campaigns/{campaign['id']}", headers=org.headers)
    await recorder.request("GET", f"/v1/items/{email['id']}/versions", headers=org.headers)
    await recorder.request(
        "PUT",
        f"/v1/items/{email['id']}/content",
        json={"content": {"subject": "Edited", "body_html": "<p>Edited</p>"}},
        headers=org.headers,
    )
    edited = (await recorder.request("GET", f"/v1/items/{email['id']}", headers=org.headers)).json()
    await recorder.request(
        "POST",
        f"/v1/items/{email['id']}/approve",
        json={"content_hash": edited["content_hash"], "facts_version": edited["facts_version"]},
        headers=org.headers,
    )
    await recorder.request(
        "POST", f"/v1/campaigns/{campaign['id']}/assets/social/regenerate", headers=org.headers
    )

    # A signed host webhook, then a forged one and an unsigned one.
    body = json.dumps(
        {"delivery_id": "d-1", "type": "updated", "event": {**event, "price": "€15"}}
    ).encode()
    signed = {
        "Authorization": f"Bearer {org.api_key}",
        "Content-Type": "application/json",
        auth.SIGNATURE_HEADER: auth.sign(org.inbound_secret, body, rt.clock.now()),
    }
    await recorder.request("POST", "/v1/events/evt-1001/changes", content=body, headers=signed)
    forged = {**signed, auth.SIGNATURE_HEADER: auth.sign("whsec_forged", body, rt.clock.now())}
    await recorder.request("POST", "/v1/events/evt-1001/changes", content=body, headers=forged)
    await recorder.request("POST", "/v1/events/evt-1001/changes", content=body, headers=org.headers)

    # Auth failures, validation failures — including one whose body carries a credential.
    await recorder.request("GET", "/v1/campaigns")
    await recorder.request("GET", "/v1/campaigns", headers={"Authorization": "Bearer ptk_wrong"})
    await recorder.request(
        "PUT",
        "/v1/connections/email",
        json={"api_key": "re_live_provider_key_123456", "from_address": 5, "extra": "x"},
        headers=org.headers,
    )
    await recorder.request(
        "PUT",
        "/v1/connections/email",
        json={"api_key": "re_live_provider_key_123456", "from_address": "news@centre.test"},
        headers=org.headers,
    )
    await recorder.request("GET", "/v1/audit", headers=org.headers)
    await recorder.request("GET", "/openapi.json")
    await recorder.request("GET", "/metrics")

    # Outbound notifications: delivered, rejected by the host, and unreachable.
    await outbound.deliver_due(rt, rt.clock.now())
    host.statuses = [500]
    host.unreachable = False
    await _enqueue_and_deliver(rt, org)
    host.unreachable = True
    await _enqueue_and_deliver(rt, org)


async def _enqueue_and_deliver(rt: Runtime, org: Org) -> None:
    from promotor.schemas.enums import WebhookEventType

    async with session_scope(rt.sessionmaker) as session:
        await outbound.enqueue(
            session,
            organisation_id=org.id,
            event_type=WebhookEventType.ITEM_FAILED,
            payload={"item_id": "i-1"},
            now=rt.clock.now(),
        )
    await outbound.deliver_due(rt, rt.clock.now())


async def test_no_secret_appears_in_any_response_or_log_record(
    logs: io.StringIO,
    rt: Runtime,
    host: FakeHost,
    event: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The organisation is created with logging already on, so issuing its key is covered too.
    async with session_scope(rt.sessionmaker) as session:
        organisation, api_key, created = await admin.create_organisation(
            rt, session, name="Test centre", host_webhook_url=fake_host.WEBHOOK_URL
        )
    org = Org(
        organisation.id, api_key, created["inbound_webhook_secret"], created["host_webhook_secret"]
    )
    host.secret = org.host_secret
    async with rt.sessionmaker() as session:
        row = await session.get_one(Organisation, org.id)
        key_row = await session.scalar(select(ApiKey))
    assert key_row is not None

    app = create_app(rt)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        recorder = Recorder(client)
        await _exercise_the_api(recorder, rt, org, host, event)

    secrets = {
        "API key": org.api_key,
        "inbound webhook secret": org.inbound_secret,
        "host webhook secret": org.host_secret,
        "promo-kit API key": fake_promokit.API_KEY,
        "encryption key": rt.settings.encryption_keys()[0],
        "email provider key sent by the caller": "re_live_provider_key_123456",
    }
    stored = {
        "API key hash": key_row.key_hash,
        "inbound secret ciphertext": row.inbound_webhook_secret_enc,
        "host secret ciphertext": row.host_webhook_secret_enc,
    }
    responses = "\n".join(recorder.seen)
    log_output = logs.getvalue() + "".join(capsys.readouterr())
    # The flow really ran, and really logged.
    assert len(recorder.seen) == 18
    assert '"event": "campaign_created"' in log_output
    assert '"event": "webhook_delivery"' in log_output
    assert "INSERT INTO api_keys" in log_output

    for name, value in secrets.items():
        assert value not in responses, f"{name} appears in a response"
        assert value not in log_output, f"{name} appears in a log record"
    # What is stored about a secret is not returned either.
    for name, value in stored.items():
        assert value is not None
        assert value not in responses, f"{name} appears in a response"
    # Signatures are computed from a secret; they are not logged.
    assert "v1=" not in log_output


async def test_an_exception_message_holding_a_secret_is_redacted_in_the_log_and_absent_from_the_response(  # noqa: E501 — the test name states the invariant
    logs: io.StringIO, rt: Runtime, org: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    from promotor.campaigns import service

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError(f"upstream rejected key {org.api_key} / {org.inbound_secret}")

    monkeypatch.setattr(service, "list_campaigns", boom)
    transport = httpx.ASGITransport(app=create_app(rt), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/v1/campaigns", headers=org.headers)

    assert response.status_code == 500
    assert response.json() == {"error": "internal_error", "details": None}
    output = logs.getvalue()
    assert "unhandled_error" in output and "RuntimeError" in output
    assert org.api_key not in output
    assert org.inbound_secret not in output


async def test_validation_errors_never_echo_the_request_body(
    client: httpx.AsyncClient, org: Org
) -> None:
    response = await client.put(
        "/v1/connections/email",
        json={"api_key": "re_live_provider_key_123456", "from_address": 5, "token": "abc"},
        headers=org.headers,
    )
    assert response.status_code == 400
    assert "re_live_provider_key_123456" not in response.text
    assert all(set(detail) == {"loc", "msg", "type"} for detail in response.json()["details"])


def _field_names(model: type[BaseModel], seen: set[type[BaseModel]] | None = None) -> set[str]:
    seen = seen if seen is not None else set()
    if model in seen:
        return set()
    seen.add(model)
    names = set(model.model_fields)
    for field in model.model_fields.values():
        for candidate in (field.annotation, *get_args(field.annotation)):
            for nested in (candidate, *get_args(candidate)):
                if isinstance(nested, type) and issubclass(nested, BaseModel):
                    names |= _field_names(nested, seen)
    return names


def test_no_response_model_has_a_credential_field() -> None:
    for model in schemas.RESPONSE_MODELS:
        for name in _field_names(model):
            assert not CREDENTIAL_NAME.search(name), f"{model.__name__}.{name}"


def test_the_one_request_that_carries_a_credential_masks_it() -> None:
    request = schemas.EmailConnectionRequest(
        api_key="re_live_provider_key_123456", from_address="news@centre.test"
    )
    assert "re_live_provider_key_123456" not in repr(request)
    assert "re_live_provider_key_123456" not in request.model_dump_json()
    assert "re_live_provider_key_123456" not in str(request.model_dump())
    carriers = {
        model.__name__
        for model in schemas.REQUEST_MODELS
        if any(CREDENTIAL_NAME.search(name) for name in _field_names(model))
    }
    assert carriers == {"EmailConnectionRequest"}


def test_secrets_are_only_stored_hashed_or_encrypted() -> None:
    # Columns named for something else: an object-store key, the publish idempotency key and
    # the agent's token counts.
    not_secrets = {
        "hosted_assets.key",
        "publish_attempts.idempotency_key",
        "agent_runs.input_tokens",
        "agent_runs.output_tokens",
    }
    for table in Base.metadata.tables.values():
        for column in table.columns:
            name = f"{table.name}.{column.name}"
            if name in not_secrets or not CREDENTIAL_NAME.search(column.name):
                continue
            assert column.name.endswith(("_enc", "_hash")), name


async def test_secrets_at_rest_are_not_plaintext(rt: Runtime, org: Org) -> None:
    async with rt.sessionmaker() as session:
        dump = ""
        for table in ("organisations", "api_keys"):
            rows = await session.execute(text(f"SELECT * FROM {table}"))
            dump += "\n".join(str(tuple(row)) for row in rows)
    for value in (org.api_key, org.inbound_secret, org.host_secret):
        assert value not in dump


def test_settings_secrets_are_registered_for_redaction(settings: Settings) -> None:
    observability.register_settings_secrets(settings)
    line = f"calling promo-kit with {fake_promokit.API_KEY}"
    assert fake_promokit.API_KEY not in observability.redact_text(line)
