"""Host notifications: the outbox and its delivery (FR-13; architecture §8.2)."""

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.helpers import Org, make_org

from promotor.db.models import WebhookOutbox
from promotor.db.session import session_scope
from promotor.runtime import Runtime
from promotor.schemas.enums import WebhookEventType
from promotor.webhooks import outbound


async def _enqueue(rt: Runtime, org: Org, **payload: Any) -> None:
    async with session_scope(rt.sessionmaker) as session:
        await outbound.enqueue(
            session,
            organisation_id=org.id,
            event_type=WebhookEventType.ITEM_NEEDS_REAPPROVAL,
            payload=payload or {"item_id": "i-1", "status": "needs_reapproval"},
            now=rt.clock.now(),
        )


async def _rows(rt: Runtime) -> list[WebhookOutbox]:
    async with rt.sessionmaker() as session:
        return list((await session.scalars(select(WebhookOutbox))).all())


def test_backoff_is_exponential_and_capped() -> None:
    assert [outbound.backoff_seconds(n) for n in (1, 2, 3, 4)] == [30, 60, 120, 240]
    assert outbound.backoff_seconds(20) == 3600


async def test_a_notification_is_delivered_signed(rt: Runtime, org: Org, host: FakeHost) -> None:
    await _enqueue(rt, org)
    await outbound.deliver_due(rt, rt.clock.now())

    [delivery] = host.deliveries
    assert delivery.signature_valid
    [row] = await _rows(rt)
    assert delivery.body == {
        "id": str(row.id),
        "type": "item.needs_reapproval",
        "created_at": "2026-10-02T09:00:00+00:00",
        "data": {"item_id": "i-1", "status": "needs_reapproval"},
    }
    assert (row.status, row.attempts, row.delivered_at) == ("delivered", 1, rt.clock.now())

    # Delivered rows are not sent again.
    await outbound.deliver_due(rt, rt.clock.now())
    assert len(host.deliveries) == 1


async def test_an_enqueue_rolled_back_with_its_change_is_never_sent(
    rt: Runtime, org: Org, host: FakeHost
) -> None:
    with pytest.raises(RuntimeError):
        async with session_scope(rt.sessionmaker) as session:
            await outbound.enqueue(
                session,
                organisation_id=org.id,
                event_type=WebhookEventType.ITEM_FAILED,
                payload={"item_id": "i-1"},
                now=rt.clock.now(),
            )
            raise RuntimeError("the change failed")
    await outbound.deliver_due(rt, rt.clock.now())
    assert host.deliveries == []
    assert await _rows(rt) == []


async def test_a_failed_delivery_is_retried_with_backoff(
    rt: Runtime, org: Org, host: FakeHost, clock: FakeClock
) -> None:
    host.statuses = [500, 503]
    await _enqueue(rt, org)
    start = clock.now()

    await outbound.deliver_due(rt, clock.now())
    [row] = await _rows(rt)
    assert (row.status, row.attempts) == ("pending", 1)
    assert row.next_attempt_at == start + timedelta(seconds=30)
    assert row.last_error == "host responded 500"

    # Not due yet: nothing is sent.
    clock.advance(29)
    await outbound.deliver_due(rt, clock.now())
    assert len(host.deliveries) == 1

    clock.advance(1)
    await outbound.deliver_due(rt, clock.now())
    [row] = await _rows(rt)
    assert (row.status, row.attempts) == ("pending", 2)
    assert row.next_attempt_at == clock.now() + timedelta(seconds=60)

    clock.advance(60)
    await outbound.deliver_due(rt, clock.now())
    [row] = await _rows(rt)
    assert (row.status, row.attempts, row.last_error) == ("delivered", 3, None)
    # Every attempt carries the same notification ID, so the host can de-duplicate.
    assert len({delivery.body["id"] for delivery in host.deliveries}) == 1


async def test_delivery_gives_up_after_the_configured_attempts(
    rt: Runtime, org: Org, host: FakeHost, clock: FakeClock
) -> None:
    rt.settings.webhook_max_attempts = 3
    host.unreachable = True
    await _enqueue(rt, org)
    for _ in range(5):
        await outbound.deliver_due(rt, clock.now())
        clock.advance(3600)
    [row] = await _rows(rt)
    assert (row.status, row.attempts) == ("failed", 3)
    assert row.last_error == "request failed: ConnectError"


async def test_an_organisation_without_a_webhook_fails_the_notification_at_once(
    rt: Runtime, host: FakeHost
) -> None:
    from promotor import admin

    async with session_scope(rt.sessionmaker) as session:
        organisation, _, _ = await admin.create_organisation(rt, session, name="No webhook")
        await outbound.enqueue(
            session,
            organisation_id=organisation.id,
            event_type=WebhookEventType.ITEM_PUBLISHED,
            payload={"item_id": "i-1"},
            now=rt.clock.now(),
        )
    await outbound.deliver_due(rt, rt.clock.now())
    [row] = await _rows(rt)
    assert row.status == "failed"
    assert host.deliveries == []


async def test_each_organisation_is_signed_with_its_own_secret(
    rt: Runtime, org: Org, host: FakeHost
) -> None:
    other = await make_org(rt, "Another centre")
    await _enqueue(rt, other)
    await outbound.deliver_due(rt, rt.clock.now())
    # The fake host checks against the first organisation's secret.
    [delivery] = host.deliveries
    assert not delivery.signature_valid
    host.secret = other.host_secret
    assert host._valid(delivery.signature, delivery.raw)


async def test_a_malformed_webhook_url_does_not_block_other_notifications(
    rt: Runtime, org: Org, host: FakeHost, clock: FakeClock
) -> None:
    from promotor import admin

    # Queued first, so it is the first row every tick picks up.
    async with session_scope(rt.sessionmaker) as session:
        broken, _, _ = await admin.create_organisation(
            rt, session, name="Broken URL", host_webhook_url="http://[::1/hooks"
        )
        await outbound.enqueue(
            session,
            organisation_id=broken.id,
            event_type=WebhookEventType.ITEM_PUBLISHED,
            payload={"item_id": "i-0"},
            now=rt.clock.now(),
        )
    clock.advance(1)
    await _enqueue(rt, org)

    await outbound.deliver_due(rt, clock.now())

    assert [delivery.body["data"]["item_id"] for delivery in host.deliveries] == ["i-1"]
    rows = {row.organisation_id: row for row in await _rows(rt)}
    assert rows[org.id].status == "delivered"
    stuck = rows[broken.id]
    assert (stuck.status, stuck.attempts, stuck.last_error) == (
        "pending",
        1,
        "request failed: InvalidURL",
    )
    assert stuck.next_attempt_at == clock.now() + timedelta(seconds=30)
