"""Publishing an approved email through the pipeline to Resend (FR-7, FR-10; architecture §11).

Resend is `FakeResend` behind `httpx.MockTransport`, answering with the responses recorded in
`tests/fixtures/resend/`. Nothing here sends a real email.
"""

import hashlib
from datetime import timedelta
from typing import Any

import httpx
import pytest
from tests.emailing import (
    API_KEY,
    FROM_ADDRESS,
    UNSUBSCRIBE_LINK,
    connect_email,
    list_connections,
    resend_transport,
)
from tests.fakes import resend as fake_resend
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.promokit import FakePromoKit
from tests.fakes.resend import CREATE, GET, METRICS, SEND, FakeResend
from tests.helpers import Org, find_item, get_item
from tests.scheduling import (
    adapter_checkpoint,
    approve_and_publish_now,
    attempts,
    audit_actions,
    publish_now,
    tick,
)

from promotor.channels import registry
from promotor.channels.base import PermanentError, PublishedRef
from promotor.channels.email import ResendEmailAdapter
from promotor.runtime import Runtime
from promotor.schemas.enums import ChannelName, FailureCode
from promotor.webhooks import outbound


@pytest.fixture
def resend() -> FakeResend:
    return FakeResend()


@pytest.fixture
def transport(promokit: FakePromoKit, host: FakeHost, resend: FakeResend) -> httpx.MockTransport:
    return resend_transport(promokit, host, resend)


def _adapter(rt: Runtime) -> ResendEmailAdapter:
    adapter = registry.get_adapter(rt, ChannelName.EMAIL)
    assert isinstance(adapter, ResendEmailAdapter)
    return adapter


async def _new_campaign(
    client: httpx.AsyncClient, org: Org, event: dict[str, Any], ref: str, **extra: Any
) -> dict[str, Any]:
    response = await client.post(
        "/v1/campaigns",
        json={"event": {**event, "host_event_ref": ref}, **extra},
        headers=org.headers,
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_connect_publish_an_approved_email_then_disconnect(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    resend: FakeResend,
    host: FakeHost,
    event: dict[str, Any],
) -> None:
    # Connect.
    await connect_email(client, org)
    email = find_item(campaign, "email")
    approved = email["content"]

    # Publish: approved, due, and sent by the worker's tick.
    await approve_and_publish_now(client, org, email)
    await tick(rt)

    item = await get_item(client, org, email["id"])
    assert item["status"] == "published"
    [broadcast_id] = resend.broadcasts
    assert item["published_ref"] == broadcast_id
    assert item["failure_code"] is None

    # Two calls, in order: create the broadcast for the list ID, then send it.
    create, send = resend.calls
    assert (create.operation, create.method, create.path) == (CREATE, "POST", "/broadcasts")
    key = f"{email['id']}:{email['current_version_id']}"
    key_digest = hashlib.sha256(key.encode()).hexdigest()[:8]
    assert create.body == {
        "segment_id": "aud_123",
        "from": FROM_ADDRESS,
        "subject": approved["subject"],
        "html": approved["body_html"].replace("{{unsubscribe}}", UNSUBSCRIBE_LINK),
        "name": f"promo-tor {email['id']} {key_digest}",
    }
    assert (send.operation, send.method) == (SEND, "POST")
    assert send.path == f"/broadcasts/{broadcast_id}/send"
    assert send.body is None
    for call in resend.calls:
        assert call.headers["authorization"] == f"Bearer {API_KEY}"
        assert call.headers["user-agent"].startswith("promo-tor/")
    [delivery] = resend.deliveries
    assert delivery["segment_id"] == "aud_123"

    # Recorded like any publish: one attempt, the audit trail, the host told.
    [attempt] = await attempts(rt, email["id"])
    assert attempt.outcome == "published"
    assert adapter_checkpoint(attempt) == {"broadcast_id": broadcast_id}
    assert "item.published" in await audit_actions(client, org, email["id"])
    await outbound.deliver_due(rt, rt.clock.now())
    [published] = host.of_type("item.published")
    assert published["data"]["item_id"] == email["id"]

    # Disconnect: the next email due has no connection to go out on, and says so.
    assert (await client.delete("/v1/connections/email", headers=org.headers)).status_code == 204
    second = await _new_campaign(client, org, event, "evt-1002", email_list_id="aud_123")
    later = find_item(second, "email")
    await approve_and_publish_now(client, org, later)
    await tick(rt)

    failed = await get_item(client, org, later["id"])
    assert (failed["status"], failed["failure_code"]) == ("failed", "connection_missing")
    assert len(resend.calls) == 2 and len(resend.deliveries) == 1


async def test_an_email_due_with_no_connection_fails_with_connection_missing(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    resend: FakeResend,
    host: FakeHost,
) -> None:
    email = find_item(campaign, "email")
    await approve_and_publish_now(client, org, email)
    await tick(rt)

    item = await get_item(client, org, email["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "connection_missing")
    assert item["failure_detail"] == "the email channel is not connected"
    assert resend.calls == []
    await outbound.deliver_due(rt, rt.clock.now())
    [failed] = host.of_type("item.failed")
    assert failed["data"]["failure_code"] == "connection_missing"


@pytest.mark.parametrize(
    "error", ["restricted_api_key", "suspended_api_key", "restricted_api_key_send_only"]
)
async def test_a_rejected_key_fails_the_item_and_marks_the_connection_expired(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    resend: FakeResend,
    host: FakeHost,
    error: str,
) -> None:
    await connect_email(client, org, api_key="re_expired_key_0123456789abc")
    resend.key_error = error
    email = find_item(campaign, "email")
    await approve_and_publish_now(client, org, email)
    await tick(rt)

    # A clear status on the item, not a silent drop (FR-7) …
    item = await get_item(client, org, email["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "connection_expired")
    recorded = fake_resend.ERRORS[error]
    assert item["failure_detail"] == (
        f"resend rejected the API key ({recorded['statusCode']} {recorded['name']}); "
        "connect email again"
    )
    assert "re_expired_key_0123456789abc" not in str(item)
    # … on the connection …
    [connection] = await list_connections(client, org)
    assert connection["status"] == "expired"
    # … and to the host.
    await outbound.deliver_due(rt, rt.clock.now())
    [failed] = host.of_type("item.failed")
    assert failed["data"]["failure_code"] == "connection_expired"
    # Nothing was sent, and nothing is tried again on a later tick.
    assert resend.deliveries == []
    await tick(rt)
    assert len(resend.calls) == 1


async def test_an_expired_connection_is_not_used_until_it_is_connected_again(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    resend: FakeResend,
) -> None:
    await connect_email(client, org, api_key="re_expired_key_0123456789abc")
    email = find_item(campaign, "email")
    await approve_and_publish_now(client, org, email)
    await tick(rt)
    assert len(resend.calls) == 1

    # Still expired: the stored key is not even tried.
    await publish_now(client, org, email["id"])
    await tick(rt)
    item = await get_item(client, org, email["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "connection_expired")
    assert "expired" in item["failure_detail"]
    assert len(resend.calls) == 1

    # Staff connect a working key and give the item a new slot. Its content has not changed,
    # so it needs no new approval (architecture §6).
    await connect_email(client, org)
    await publish_now(client, org, email["id"])
    await tick(rt)
    item = await get_item(client, org, email["id"])
    assert item["status"] == "published"
    assert len(resend.deliveries) == 1


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        ("domain_not_verified", "resend answered 403 validation_error: The `domain.com` domain"),
        ("contacts_quota", "resend answered 403 validation_error: You have reached your contacts"),
        ("monthly_quota_exceeded", "resend answered 429 monthly_quota_exceeded: You have exceeded"),
        ("invalid_parameter", "resend answered 422 invalid_parameter: The `parameter` must be"),
    ],
)
async def test_a_refusal_that_is_not_about_the_key_fails_the_item_and_keeps_the_connection(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    resend: FakeResend,
    error: str,
    detail: str,
) -> None:
    await connect_email(client, org)
    resend.fail(CREATE, error)
    email = find_item(campaign, "email")
    await approve_and_publish_now(client, org, email)
    await tick(rt)

    item = await get_item(client, org, email["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "channel_error")
    assert item["failure_detail"].startswith(detail)
    [connection] = await list_connections(client, org)
    assert connection["status"] == "connected"
    assert resend.deliveries == []


@pytest.mark.parametrize(
    "error", ["rate_limit_exceeded", "resource_locked", "application_error", "service_unavailable"]
)
async def test_a_passing_error_is_retried_on_the_next_tick(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    resend: FakeResend,
    clock: FakeClock,
    error: str,
) -> None:
    await connect_email(client, org)
    resend.fail(CREATE, error)
    email = find_item(campaign, "email")
    await approve_and_publish_now(client, org, email)
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "scheduled"

    clock.advance(30)
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "published"
    assert len(resend.deliveries) == 1
    first, second = await attempts(rt, email["id"])
    assert (first.outcome, second.outcome) == ("retry", "published")


async def test_an_unreachable_resend_is_retried_until_the_grace_window_ends(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    resend: FakeResend,
    clock: FakeClock,
) -> None:
    await connect_email(client, org)
    resend.unreachable = True
    email = find_item(campaign, "email")
    await approve_and_publish_now(client, org, email)
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "scheduled"

    clock.advance(timedelta(seconds=rt.settings.publish_grace_seconds + 1))
    await tick(rt)
    item = await get_item(client, org, email["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "missed_slot")
    assert resend.deliveries == []


async def test_an_email_with_no_list_id_is_not_sent(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    event: dict[str, Any],
    resend: FakeResend,
) -> None:
    await connect_email(client, org)
    campaign = await _new_campaign(client, org, event, "evt-2001")
    assert campaign["email_list_id"] is None
    email = find_item(campaign, "email")
    await approve_and_publish_now(client, org, email)
    await tick(rt)

    item = await get_item(client, org, email["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "constraint_violation")
    assert item["failure_detail"] == "the campaign has no email list ID to send to"
    assert resend.calls == []


async def test_a_broadcast_cancelled_at_resend_mid_delivery_fails_the_item(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    resend: FakeResend,
    clock: FakeClock,
) -> None:
    await connect_email(client, org)
    resend.time_out(SEND, applied=True)
    email = find_item(campaign, "email")
    await approve_and_publish_now(client, org, email)
    await tick(rt)
    [broadcast_id] = resend.broadcasts
    resend.set_status(broadcast_id, "canceled")

    clock.advance(rt.settings.publishing_timeout_seconds + 1)
    await tick(rt)
    item = await get_item(client, org, email["id"])
    assert (item["status"], item["failure_code"]) == ("failed", "channel_error")
    assert "cancelled at Resend" in item["failure_detail"]
    # It is not sent a second time.
    assert len(resend.of(SEND)) == 1


async def test_a_draft_deleted_at_resend_is_created_again_and_sent_once(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    resend: FakeResend,
    clock: FakeClock,
) -> None:
    await connect_email(client, org)
    resend.fail(SEND, "service_unavailable")
    email = find_item(campaign, "email")
    await approve_and_publish_now(client, org, email)
    await tick(rt)
    [first_id] = resend.broadcasts
    # Only a draft can be deleted at Resend, so a missing broadcast was never sent.
    resend.delete(first_id)

    clock.advance(30)
    await tick(rt)
    item = await get_item(client, org, email["id"])
    assert item["status"] == "published"
    assert item["published_ref"] != first_id
    assert [delivery["id"] for delivery in resend.deliveries] == [item["published_ref"]]
    assert [call.operation for call in resend.calls] == [CREATE, SEND, GET, CREATE, SEND]


async def test_an_unrecognised_broadcast_status_is_neither_confirmed_nor_sent_again(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    resend: FakeResend,
    clock: FakeClock,
) -> None:
    await connect_email(client, org)
    resend.time_out(SEND, applied=True)
    email = find_item(campaign, "email")
    await approve_and_publish_now(client, org, email)
    await tick(rt)
    [broadcast_id] = resend.broadcasts
    resend.set_status(broadcast_id, "processing")

    clock.advance(rt.settings.publishing_timeout_seconds + 1)
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "publishing"
    assert len(resend.of(SEND)) == 1

    # Once Resend reports a status the adapter knows, the item is recorded.
    resend.set_status(broadcast_id, "sent")
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "published"
    assert len(resend.of(SEND)) == 1


# --- Approval and metrics ---------------------------------------------------------------------


async def test_an_email_without_the_unsubscribe_placeholder_cannot_be_approved(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    email = find_item(campaign, "email")
    edited = await client.put(
        f"/v1/items/{email['id']}/content",
        json={"content": {"subject": "Jazz Night", "body_html": "<p>No way out</p>"}},
        headers=org.headers,
    )
    assert edited.status_code == 200, edited.text
    item = edited.json()

    response = await client.post(
        f"/v1/items/{email['id']}/approve",
        json={"content_hash": item["content_hash"], "facts_version": item["facts_version"]},
        headers=org.headers,
    )
    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "constraint_violation"
    assert [violation["code"] for violation in body["details"]] == ["unsubscribe_missing"]
    assert (await get_item(client, org, email["id"]))["status"] == "draft"


async def _published_ref(rt: Runtime, org: Org, item: dict[str, Any]) -> PublishedRef:
    return PublishedRef(
        item_id=item["id"],
        organisation_id=org.id,
        ref=item["published_ref"],
        url=None,
        published_at=rt.clock.now(),
    )


async def test_email_metrics_are_whole_broadcast_counts(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    resend: FakeResend,
    clock: FakeClock,
) -> None:
    await connect_email(client, org)
    email = find_item(campaign, "email")
    await approve_and_publish_now(client, org, email)
    await tick(rt)
    item = await get_item(client, org, email["id"])
    published = await _published_ref(rt, org, item)
    clock.advance(timedelta(days=2))

    sample = await _adapter(rt).fetch_metrics(published)

    # The recorded response: two counts and a rate. Only the counts are kept.
    assert sample is not None
    assert sample.source == "resend"
    assert sample.metrics == {"sent": 1204, "delivered": 1180}
    assert sample.collected_at == clock.now()
    [call] = resend.of(METRICS)
    assert (call.method, call.path) == ("GET", "/emails/metrics")
    assert call.query == {
        "broadcast_id": item["published_ref"],
        "metrics": "sent,delivered,bounced,complained,unsubscribed,opened,unique_opened,"
        "clicked,unique_clicked",
        "start_date": "2026-10-02",
    }


async def test_email_metrics_with_no_counts_are_no_sample(
    client: httpx.AsyncClient, org: Org, rt: Runtime, resend: FakeResend
) -> None:
    await connect_email(client, org)
    published = PublishedRef(
        item_id=org.id, organisation_id=org.id, ref="b-1", url=None, published_at=rt.clock.now()
    )
    for totals in ({}, None, {"open_rate": 50.0}, {"sent": True, "delivered": "many"}):
        resend.metrics = {**resend.metrics, "totals": totals}
        assert await _adapter(rt).fetch_metrics(published) is None


async def test_email_metrics_need_a_usable_connection(rt: Runtime, org: Org) -> None:
    published = PublishedRef(
        item_id=org.id, organisation_id=org.id, ref="b-1", url=None, published_at=rt.clock.now()
    )
    with pytest.raises(PermanentError) as raised:
        await _adapter(rt).fetch_metrics(published)
    assert raised.value.failure_code == FailureCode.CONNECTION_MISSING
