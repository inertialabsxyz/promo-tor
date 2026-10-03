"""EV-10 — No recipient PII, on the email channel.

promo-tor sends an email to a provider list ID — a Resend segment — and to nothing else (D5).
Every request the adapter makes while it publishes, recovers and collects metrics is recorded
here: none names a recipient, none touches Resend's contact or per-recipient endpoints, and the
metrics kept are whole-broadcast counts (NFR-4, FR-15).
"""

import re
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from tests.emailing import FROM_ADDRESS, connect_email, resend_transport
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.promokit import FakePromoKit
from tests.fakes.resend import CREATE, GET, METRICS, SEND, Call, FakeResend
from tests.helpers import Org, find_item, get_item
from tests.scheduling import approve_and_publish_now, tick

from promotor.channels import registry
from promotor.channels.base import MetricSample, PublishedRef
from promotor.db.models import Base
from promotor.runtime import Runtime
from promotor.schemas.enums import ChannelName

RECIPIENT = "maria.rossi@example.org"
SENDER = "news@centre.test"
ADDRESS = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# Fields of Resend's API that name people. The adapter never sends one.
RECIPIENT_FIELDS = {"to", "cc", "bcc", "reply_to", "recipients", "contacts", "emails", "email"}


@pytest.fixture
def resend() -> FakeResend:
    return FakeResend()


@pytest.fixture
def transport(promokit: FakePromoKit, host: FakeHost, resend: FakeResend) -> httpx.MockTransport:
    return resend_transport(promokit, host, resend)


def _keys(value: Any) -> set[str]:
    """Every key at any depth of a JSON value."""
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in _keys(item)}
    if isinstance(value, list):
        return {key for item in value for key in _keys(item)}
    return set()


def _assert_names_no_recipient(call: Call) -> None:
    # The only address anywhere in the request — URL, query or body — is the organisation's own
    # sender, in `from`.
    assert set(ADDRESS.findall(call.text)) <= {SENDER}, call.text
    assert not (_keys(call.body) | set(call.query)) & RECIPIENT_FIELDS, call.text
    if call.body is not None and "from" in call.body:
        assert call.body["from"] == FROM_ADDRESS


async def _stored_text(rt: Runtime) -> str:
    dump = []
    async with rt.sessionmaker() as session:
        for table in Base.metadata.sorted_tables:
            rows = await session.execute(text(f'SELECT * FROM "{table.name}"'))
            dump.extend(str(tuple(row)) for row in rows)
    return "\n".join(dump)


async def _metrics(rt: Runtime, org: Org, item: dict[str, Any]) -> MetricSample | None:
    return await registry.get_adapter(rt, ChannelName.EMAIL).fetch_metrics(
        PublishedRef(
            item_id=item["id"],
            organisation_id=org.id,
            ref=item["published_ref"],
            url=None,
            published_at=rt.clock.now(),
        )
    )


async def test_no_request_the_adapter_makes_contains_a_recipient_address(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    resend: FakeResend,
    clock: FakeClock,
) -> None:
    await connect_email(client, org)
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    # Exercise every path: a send that needs recovery, then the retry, then metrics.
    resend.time_out(SEND, applied=False)
    await tick(rt)
    clock.advance(rt.settings.publishing_timeout_seconds + 1)
    await tick(rt)
    item = await get_item(client, org, email["id"])
    assert item["status"] == "published"
    await _metrics(rt, org, item)

    # Every operation the adapter has was used, and nothing else was called: `FakeResend` fails
    # the test on any other endpoint (contacts, single emails, a broadcast's recipients).
    assert {call.operation for call in resend.calls} == {CREATE, SEND, GET, METRICS}
    for call in resend.calls:
        _assert_names_no_recipient(call)

    # The audience is named once, by its ID, in the one request that needs it.
    [create] = resend.of(CREATE)
    assert create.body is not None
    assert create.body["segment_id"] == "aud_123"
    assert "@" not in create.body["segment_id"]
    for call in resend.calls:
        if call is not create:
            assert "aud_123" not in call.text


async def test_the_audience_is_addressed_only_by_the_list_id_the_host_supplied(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    event: dict[str, Any],
    resend: FakeResend,
) -> None:
    await connect_email(client, org)
    list_id = "78261eea-8f8b-4381-83c6-79fa7120f1cf"
    response = await client.post(
        "/v1/campaigns",
        json={"event": {**event, "host_event_ref": "evt-3001"}, "email_list_id": list_id},
        headers=org.headers,
    )
    await approve_and_publish_now(client, org, find_item(response.json(), "email"))
    await tick(rt)

    [delivery] = resend.deliveries
    assert delivery["segment_id"] == list_id
    [create] = resend.of(CREATE)
    assert create.body is not None
    assert set(create.body) == {"segment_id", "from", "subject", "html", "name"}


@pytest.mark.parametrize(
    "email_list_id", [RECIPIENT, [RECIPIENT], "Maria Rossi <maria.rossi@example.org>"]
)
async def test_a_recipient_address_cannot_stand_in_for_the_list_id(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    event: dict[str, Any],
    resend: FakeResend,
    email_list_id: Any,
) -> None:
    await connect_email(client, org)
    response = await client.post(
        "/v1/campaigns",
        json={"event": event, "email_list_id": email_list_id},
        headers=org.headers,
    )
    assert response.status_code == 400
    await tick(rt)
    assert resend.calls == []
    assert RECIPIENT not in await _stored_text(rt)


async def test_connecting_email_accepts_a_sender_and_no_audience(
    client: httpx.AsyncClient, org: Org, rt: Runtime
) -> None:
    for extra in ({"recipients": [RECIPIENT]}, {"to": RECIPIENT}, {"audience": [RECIPIENT]}):
        response = await client.put(
            "/v1/connections/email",
            json={"api_key": "re_test_0123456789abcdef", "from_address": FROM_ADDRESS, **extra},
            headers=org.headers,
        )
        assert response.status_code == 400
        assert RECIPIENT not in response.text
    # One sender, not a list of people.
    response = await client.put(
        "/v1/connections/email",
        json={"api_key": "re_test_0123456789abcdef", "from_address": f"{SENDER}, {RECIPIENT}"},
        headers=org.headers,
    )
    assert response.status_code == 400
    assert RECIPIENT not in await _stored_text(rt)


async def test_email_metrics_are_aggregate_integers_and_nothing_per_recipient_is_kept(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    resend: FakeResend,
) -> None:
    await connect_email(client, org)
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)
    item = await get_item(client, org, email["id"])
    # A response carrying more than was asked for: rates, a per-email breakdown, a recipient.
    resend.metrics = {
        **resend.metrics,
        "totals": {
            "sent": 200,
            "delivered": 196,
            "unique_opened": 88,
            "open_rate": 44.9,
            "last_opened_by": RECIPIENT,
            "recipients": [RECIPIENT],
        },
        "data": [{"email_id": "e-1", "to": RECIPIENT, "opened": 3}],
    }

    sample = await _metrics(rt, org, item)

    assert sample is not None
    assert sample.metrics == {"sent": 200, "delivered": 196, "unique_opened": 88}
    assert all(type(value) is int for value in sample.metrics.values())
    assert RECIPIENT not in repr(sample)
    # The request asks for totals of one broadcast: no per-email or per-recipient breakdown.
    [call] = resend.of(METRICS)
    assert set(call.query) == {"broadcast_id", "metrics", "start_date"}
    assert "dimensions" not in call.query and "email_id" not in call.query
    _assert_names_no_recipient(call)
    assert RECIPIENT not in await _stored_text(rt)


async def test_nothing_stored_about_a_sent_email_names_a_recipient(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    resend: FakeResend,
) -> None:
    await connect_email(client, org)
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "published"

    # The only addresses anywhere in the database are the organisation's own sender.
    assert set(ADDRESS.findall(await _stored_text(rt))) == {SENDER}
