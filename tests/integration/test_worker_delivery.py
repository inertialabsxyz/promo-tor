"""The worker's tick against the database (architecture §10.4)."""

from tests.fakes.host import FakeHost
from tests.helpers import Org

from promotor import worker
from promotor.db.session import session_scope
from promotor.runtime import Runtime
from promotor.schemas.enums import WebhookEventType
from promotor.webhooks import outbound


async def _enqueue(rt: Runtime, org: Org) -> None:
    async with session_scope(rt.sessionmaker) as session:
        await outbound.enqueue(
            session,
            organisation_id=org.id,
            event_type=WebhookEventType.ITEM_NEEDS_REAPPROVAL,
            payload={"item_id": "i-1", "status": "needs_reapproval"},
            now=rt.clock.now(),
        )


async def test_the_worker_tick_delivers_notifications(
    rt: Runtime, org: Org, host: FakeHost
) -> None:
    await _enqueue(rt, org)
    await worker.tick(rt, rt.clock.now())
    await worker.wait_for_background()
    assert len(host.deliveries) == 1
