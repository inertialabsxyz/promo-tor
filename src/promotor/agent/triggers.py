"""Agent triggers (architecture §14.2; FR-16). Owner: Phase A.7.

A trigger is an `agent_runs` row with status `pending` and a `not_before` time. `enqueue` is called
by earlier phases' code — on sold-out, published and failed — and by sales intake. Nothing is
queued and nothing runs when `Settings.agent_enabled` is false.
"""

import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from promotor.audit import service as audit
from promotor.auth import Actor
from promotor.db.models import AgentRun, Campaign, Event
from promotor.db.session import session_scope
from promotor.observability import AGENT_RUNS
from promotor.runtime import Runtime
from promotor.schemas.enums import (
    ActorType,
    AgentRunStatus,
    AgentTrigger,
    CampaignStatus,
    EventStatus,
)

log = structlog.get_logger(__name__)

# A run still `running` after this many time limits was lost with its worker.
LOST_RUN_TIMEOUTS = 2
_PENDING = text("status = 'pending'")


async def enqueue(
    rt: Runtime,
    session: AsyncSession,
    campaign_id: uuid.UUID,
    trigger: AgentTrigger,
    not_before: datetime,
) -> None:
    """Called on sold-out (A.1), on published and failed (A.2) and on a sales milestone: queue
    a run, unless one of this trigger type is already pending for the campaign."""
    if not rt.settings.agent_enabled:
        return
    await session.execute(
        insert(AgentRun)
        .values(
            id=uuid.uuid4(),
            campaign_id=campaign_id,
            trigger=trigger.value,
            status=AgentRunStatus.PENDING.value,
            not_before=not_before,
            created_at=rt.clock.now(),
        )
        .on_conflict_do_nothing(index_elements=["campaign_id", "trigger"], index_where=_PENDING)
    )


def event_has_passed(payload: Mapping[str, Any], now: datetime) -> bool:
    """True if the event has an `eventDate` and it is before `now`."""
    raw = payload.get("eventDate")
    return isinstance(raw, str) and bool(raw) and datetime.fromisoformat(raw) < now


async def add_scheduled(rt: Runtime, session: AsyncSession, now: datetime) -> None:
    """Keep one pending `scheduled` run for each live campaign, `agent_run_interval_seconds`
    after the one before it.

    A campaign is live while it is `active`, its event is not cancelled and the event's date
    has not passed: there is nothing left to propose for an event that is over.
    """
    interval = timedelta(seconds=rt.settings.agent_run_interval_seconds)
    scheduled = AgentRun.trigger == AgentTrigger.SCHEDULED.value
    waiting = (
        select(AgentRun.id)
        .where(
            AgentRun.campaign_id == Campaign.id,
            scheduled,
            AgentRun.status.in_([AgentRunStatus.PENDING.value, AgentRunStatus.RUNNING.value]),
        )
        .exists()
    )
    latest = (
        select(func.max(AgentRun.not_before))
        .where(AgentRun.campaign_id == Campaign.id, scheduled)
        .scalar_subquery()
    )
    rows = await session.execute(
        select(Campaign.id, Campaign.created_at, Event.payload, latest)
        .join(Event, Event.id == Campaign.event_id)
        .where(
            Campaign.status == CampaignStatus.ACTIVE.value,
            Event.status != EventStatus.CANCELLED.value,
            ~waiting,
        )
    )
    for campaign_id, created_at, payload, last_not_before in rows.all():
        if event_has_passed(payload, now):
            continue
        # Never in the past: after downtime the campaign gets one run, not one per missed day.
        due = max((last_not_before or created_at) + interval, now)
        await enqueue(rt, session, campaign_id, AgentTrigger.SCHEDULED, due)


async def close_lost_runs(rt: Runtime, session: AsyncSession, now: datetime) -> None:
    """Mark runs left `running` by a worker that died as `timeout`.

    The runner did not record such a run, so its `agent.run` audit entry is written here: every
    run has one (FR-14)."""
    limit = timedelta(seconds=rt.settings.agent_run_timeout_seconds * LOST_RUN_TIMEOUTS)
    lost = (
        await session.execute(
            update(AgentRun)
            .where(
                AgentRun.status == AgentRunStatus.RUNNING.value,
                AgentRun.started_at < now - limit,
            )
            .values(
                status=AgentRunStatus.TIMEOUT.value,
                finished_at=now,
                error="the run did not finish: its worker stopped",
            )
            .returning(AgentRun.id, AgentRun.campaign_id, AgentRun.trigger)
        )
    ).all()
    for run_id, campaign_id, trigger in lost:
        campaign = await session.get_one(Campaign, campaign_id)
        await audit.record(
            session,
            organisation_id=campaign.organisation_id,
            campaign_id=campaign.id,
            action="agent.run",
            actor=Actor(ActorType.AGENT, str(run_id)),
            at=now,
            detail={"trigger": trigger, "status": AgentRunStatus.TIMEOUT.value, "lost": True},
        )
        AGENT_RUNS.labels(outcome=AgentRunStatus.TIMEOUT.value).inc()
        log.warning("agent_run_lost", agent_run_id=str(run_id))


async def claim_due(rt: Runtime, session: AsyncSession, now: datetime) -> uuid.UUID | None:
    """Mark the pending run that has waited longest as `running`; None if none is due."""
    run = await session.scalar(
        select(AgentRun)
        .where(AgentRun.status == AgentRunStatus.PENDING.value, AgentRun.not_before <= now)
        .order_by(AgentRun.not_before, AgentRun.created_at, AgentRun.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if run is None:
        return None
    run.status = AgentRunStatus.RUNNING.value
    run.started_at = rt.clock.now()
    return run.id


async def run_due(rt: Runtime, now: datetime) -> None:
    """Periodic task: add `scheduled` triggers for active campaigns and start at most one pending
    run whose `not_before` has passed; the rest stay `pending` for the next tick (§10.4)."""
    if not rt.settings.agent_enabled:
        return
    # Imported here: `runner` imports the tools, which import the services that call `enqueue`.
    from promotor.agent import runner

    async with session_scope(rt.sessionmaker) as session:
        await close_lost_runs(rt, session, now)
        await add_scheduled(rt, session, now)
    async with session_scope(rt.sessionmaker) as session:
        run_id = await claim_due(rt, session, now)
    if run_id is not None:
        await runner.run(rt, run_id)
