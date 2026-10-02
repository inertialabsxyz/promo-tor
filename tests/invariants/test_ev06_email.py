"""EV-6 — Idempotent publishing, on the email channel.

A retry after a timeout or an error yields exactly one send (FR-5, NFR-2). Resend has no
idempotency key for broadcasts, so this rests on the checkpoint: the broadcast ID is saved before
the send call, and every later attempt reads the broadcast's status before sending anything
(architecture §10.3, §11).

`FakeResend` does not de-duplicate — sending a broadcast twice delivers it twice — so every
"exactly one" below is the adapter's and the pipeline's doing.
"""

from typing import Any

import httpx
import pytest
from tests.emailing import connect_email, resend_transport
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.promokit import FakePromoKit
from tests.fakes.resend import CREATE, GET, SEND, FakeResend
from tests.helpers import Org, find_item, get_item
from tests.scheduling import adapter_checkpoint, approve_and_publish_now, attempts, tick

from promotor.runtime import Runtime
from promotor.webhooks import outbound


@pytest.fixture
def resend() -> FakeResend:
    return FakeResend()


@pytest.fixture
def transport(promokit: FakePromoKit, host: FakeHost, resend: FakeResend) -> httpx.MockTransport:
    return resend_transport(promokit, host, resend)


@pytest.fixture
async def email(client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]) -> dict[str, Any]:
    """The campaign's email: connected, approved and due now."""
    await connect_email(client, org)
    return await approve_and_publish_now(client, org, find_item(campaign, "email"))


def _past_timeout(rt: Runtime, clock: FakeClock) -> None:
    clock.advance(rt.settings.publishing_timeout_seconds + 1)


def _operations(resend: FakeResend) -> list[str]:
    return [call.operation for call in resend.calls]


async def _assert_published_once(
    client: httpx.AsyncClient, org: Org, rt: Runtime, resend: FakeResend, email: dict[str, Any]
) -> dict[str, Any]:
    """The item is published, the segment received exactly one email, and more ticks send
    nothing more."""
    for _ in range(3):
        await tick(rt)
    item = await get_item(client, org, email["id"])
    assert item["status"] == "published"
    assert len(resend.deliveries) == 1
    assert item["published_ref"] == resend.deliveries[0]["id"]
    return item


async def test_a_sent_email_is_never_sent_again(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    resend: FakeResend,
    email: dict[str, Any],
    clock: FakeClock,
) -> None:
    for _ in range(5):
        await tick(rt)
        clock.advance(600)
    await _assert_published_once(client, org, rt, resend, email)
    assert _operations(resend) == [CREATE, SEND]
    assert len(await attempts(rt, email["id"])) == 1


async def test_a_timeout_after_the_broadcast_was_created_yields_exactly_one_send(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    resend: FakeResend,
    email: dict[str, Any],
    clock: FakeClock,
) -> None:
    # The broadcast exists and its ID is checkpointed; the send call then gets no answer, and
    # Resend did not act on it.
    resend.time_out(SEND, applied=False)
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "publishing"
    [broadcast_id] = resend.broadcasts
    [attempt] = await attempts(rt, email["id"])
    assert adapter_checkpoint(attempt) == {"broadcast_id": broadcast_id}
    assert resend.deliveries == []

    _past_timeout(rt, clock)
    item = await _assert_published_once(client, org, rt, resend, email)
    # Recovery asked first, found a draft, and sent the *same* broadcast: no second one was made.
    assert _operations(resend) == [CREATE, SEND, GET, GET, SEND]
    assert list(resend.broadcasts) == [broadcast_id] == [item["published_ref"]]


async def test_a_timeout_after_the_broadcast_was_sent_yields_exactly_one_send(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    resend: FakeResend,
    email: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
) -> None:
    # Resend took the send, but its answer never arrived.
    resend.time_out(SEND, applied=True)
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "publishing"
    assert len(resend.deliveries) == 1

    _past_timeout(rt, clock)
    await _assert_published_once(client, org, rt, resend, email)
    # Recovery read the status, saw it was already going out, and recorded it. No second send.
    assert _operations(resend) == [CREATE, SEND, GET]
    [attempt] = await attempts(rt, email["id"])
    assert attempt.outcome == "published"
    await outbound.deliver_due(rt, rt.clock.now())
    assert len(host.of_type("item.published")) == 1


async def test_a_send_resend_took_but_answered_with_an_error_is_not_sent_again(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    resend: FakeResend,
    email: dict[str, Any],
    clock: FakeClock,
) -> None:
    resend.fail(SEND, "application_error", applied=True)
    await tick(rt)
    # A passing error: back to `scheduled` for the next tick — which asks before it sends.
    assert (await get_item(client, org, email["id"]))["status"] == "scheduled"

    clock.advance(30)
    await _assert_published_once(client, org, rt, resend, email)
    assert _operations(resend) == [CREATE, SEND, GET]


async def test_a_create_whose_answer_was_lost_leaves_a_draft_and_one_send(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    resend: FakeResend,
    email: dict[str, Any],
    clock: FakeClock,
) -> None:
    # Resend made the draft, but the ID never came back, so none was checkpointed.
    resend.time_out(CREATE, applied=True)
    await tick(rt)
    assert (await get_item(client, org, email["id"]))["status"] == "publishing"
    [attempt] = await attempts(rt, email["id"])
    assert adapter_checkpoint(attempt) == {}

    _past_timeout(rt, clock)
    item = await _assert_published_once(client, org, rt, resend, email)
    # The lost draft stays a draft — a draft is never delivered — and a second one was sent.
    lost, sent = resend.broadcasts.values()
    assert (lost["status"], sent["status"]) == ("draft", "queued")
    assert item["published_ref"] == sent["id"]
    assert _operations(resend) == [CREATE, CREATE, SEND]


async def test_a_create_that_never_reached_resend_is_simply_retried(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    resend: FakeResend,
    email: dict[str, Any],
    clock: FakeClock,
) -> None:
    resend.time_out(CREATE, applied=False)
    await tick(rt)
    _past_timeout(rt, clock)
    await _assert_published_once(client, org, rt, resend, email)
    assert len(resend.broadcasts) == 1


async def test_repeated_failures_of_the_send_still_yield_one_send(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    resend: FakeResend,
    email: dict[str, Any],
    clock: FakeClock,
) -> None:
    resend.fail(SEND, "service_unavailable", times=3)
    for _ in range(3):
        await tick(rt)
        clock.advance(30)
    assert resend.deliveries == []

    await _assert_published_once(client, org, rt, resend, email)
    # One broadcast throughout: every retry resumed from the checkpointed ID.
    assert len(resend.broadcasts) == 1
    assert len(resend.of(CREATE)) == 1
    keys = {attempt.idempotency_key for attempt in await attempts(rt, email["id"])}
    assert keys == {f"{email['id']}:{email['current_version_id']}"}


async def test_two_workers_recovering_the_same_email_send_it_once(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    resend: FakeResend,
    email: dict[str, Any],
    clock: FakeClock,
) -> None:
    resend.time_out(SEND, applied=False)
    await tick(rt)
    _past_timeout(rt, clock)
    other = Runtime(
        settings=rt.settings,
        clock=rt.clock,
        sessionmaker=rt.sessionmaker,
        http=rt.http,
        adapters=rt.adapters,
    )
    await tick(rt)
    await tick(other)
    await _assert_published_once(client, org, rt, resend, email)
