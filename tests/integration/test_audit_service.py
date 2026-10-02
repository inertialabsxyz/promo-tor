"""Recording and querying the audit trail (FR-14)."""

import uuid
from datetime import timedelta

from tests.helpers import Org, make_org

from promotor.audit import service as audit
from promotor.auth import SYSTEM_ACTOR, Actor
from promotor.db.session import session_scope
from promotor.runtime import Runtime
from promotor.schemas.enums import ActorType


async def _record(rt: Runtime, org: Org, action: str, actor: Actor, minutes: int) -> None:
    async with session_scope(rt.sessionmaker) as session:
        await audit.record(
            session,
            organisation_id=org.id,
            action=action,
            actor=actor,
            at=rt.clock.now() + timedelta(minutes=minutes),
            detail={"n": minutes},
        )


async def test_records_say_who_or_what_did_it_and_when(rt: Runtime, org: Org) -> None:
    staff = Actor(ActorType.STAFF, "staff-42")
    agent = Actor(ActorType.AGENT, str(uuid.uuid4()))
    await _record(rt, org, "item.approved", staff, 0)
    await _record(rt, org, "proposal.created", agent, 1)
    await _record(rt, org, "item.published", SYSTEM_ACTOR, 2)

    async with rt.sessionmaker() as session:
        entries = await audit.query(session, org.id)
    # Newest first.
    assert [(e.action, e.actor_type, e.actor_ref) for e in entries] == [
        ("item.published", "system", None),
        ("proposal.created", "agent", agent.ref),
        ("item.approved", "staff", "staff-42"),
    ]
    assert entries[2].at == rt.clock.now()
    assert entries[0].detail == {"n": 2}


async def test_query_filters_pages_and_stays_inside_the_organisation(rt: Runtime, org: Org) -> None:
    other = await make_org(rt, "Another centre")
    staff = Actor(ActorType.STAFF, "staff-42")
    for minute in range(5):
        await _record(rt, org, "item.approved" if minute % 2 else "item.cancelled", staff, minute)
    await _record(rt, other, "item.approved", staff, 0)

    start = rt.clock.now()
    async with rt.sessionmaker() as session:
        assert len(await audit.query(session, org.id)) == 5
        assert len(await audit.query(session, other.id)) == 1
        assert len(await audit.query(session, org.id, action="item.approved")) == 2
        assert len(await audit.query(session, org.id, actor_type=ActorType.AGENT)) == 0
        since = await audit.query(session, org.id, since=start + timedelta(minutes=3))
        assert [e.detail["n"] for e in since] == [4, 3]
        until = await audit.query(session, org.id, until=start + timedelta(minutes=1))
        assert [e.detail["n"] for e in until] == [1, 0]
        page = await audit.query(session, org.id, limit=2, offset=1)
        assert [e.detail["n"] for e in page] == [3, 2]
        # The limit is capped.
        assert len(await audit.query(session, org.id, limit=10_000)) == 5
