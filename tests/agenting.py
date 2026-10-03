"""Helpers for the campaign-agent, proposal and metrics tests (Phase A.7).

A test module that runs the agent overrides the `settings` fixture with `agent_on(settings)`:
every item goes to the recording fake channel and the agent is enabled. The agent's model is
always the scripted fake (`tests/fakes/agent_model.py`).
"""

import uuid
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy import select

from promotor.agent import runner
from promotor.config import Settings
from promotor.db.models import AgentRun, Base, Proposal
from promotor.db.session import session_scope
from promotor.proposals import service as proposals
from promotor.runtime import Runtime
from promotor.schemas.enums import AgentRunStatus, AgentTrigger, Platform, ProposalKind
from tests.fakes.agent_model import FakeAgentModel, Step
from tests.helpers import Org
from tests.scheduling import fake_only

SALES = "/v1/events/evt-1001/sales"
CHANGES = "/v1/events/evt-1001/changes"


def agent_on(settings: Settings, **overrides: Any) -> Settings:
    # No key, whatever the environment holds: no test can reach the real model.
    return fake_only(settings).model_copy(
        update={"agent_enabled": True, "anthropic_api_key": None, **overrides}
    )


async def add_run(
    rt: Runtime,
    campaign_id: str,
    trigger: AgentTrigger = AgentTrigger.SCHEDULED,
    status: AgentRunStatus = AgentRunStatus.PENDING,
) -> uuid.UUID:
    """A pending agent run that is due now, as a trigger would queue it."""
    now = rt.clock.now()
    async with session_scope(rt.sessionmaker) as session:
        run = AgentRun(
            id=uuid.uuid4(),
            campaign_id=uuid.UUID(campaign_id),
            trigger=trigger.value,
            status=status.value,
            not_before=now,
            created_at=now,
        )
        session.add(run)
    return run.id


async def run_agent(
    rt: Runtime,
    campaign: dict[str, Any],
    script: list[Step],
    *,
    trigger: AgentTrigger = AgentTrigger.SCHEDULED,
    model: FakeAgentModel | None = None,
) -> tuple[FakeAgentModel, AgentRun]:
    """Run the agent once on the campaign with a scripted model. Returns the model, which
    recorded what it was sent, and the finished run."""
    fake = model or FakeAgentModel(script=list(script))
    rt.agent_model_override = fake
    run_id = await add_run(rt, campaign["id"], trigger)
    await runner.run(rt, run_id)
    async with rt.sessionmaker() as session:
        return fake, await session.get_one(AgentRun, run_id)


async def agent_runs(rt: Runtime) -> list[AgentRun]:
    async with rt.sessionmaker() as session:
        rows = await session.scalars(select(AgentRun).order_by(AgentRun.created_at, AgentRun.id))
        return list(rows)


async def propose(rt: Runtime, campaign: dict[str, Any], **fields: Any) -> dict[str, Any]:
    """Create a proposal the way the agent's `create_proposal` tool does, without a model."""
    run_id = await add_run(rt, campaign["id"], status=AgentRunStatus.OK)
    async with session_scope(rt.sessionmaker) as session:
        fields.setdefault("rationale", "Sales are slow for the time left.")
        fields.setdefault("evidence", {"tickets_sold": 20, "capacity": 100})
        proposal = await proposals.create(
            rt, session, campaign_id=uuid.UUID(campaign["id"]), agent_run_id=run_id, **fields
        )
        proposal_id = proposal.id
    async with rt.sessionmaker() as session:
        row = await session.get_one(Proposal, proposal_id)
        return {column.name: getattr(row, column.name) for column in Proposal.__table__.columns} | {
            "id": str(row.id)
        }


async def propose_new_post(
    rt: Runtime, campaign: dict[str, Any], at: datetime, text: str = "One more post", **fields: Any
) -> dict[str, Any]:
    return await propose(
        rt,
        campaign,
        kind=ProposalKind.NEW_POST,
        platform=Platform.X,
        proposed_content={"text": text},
        proposed_scheduled_at=at,
        **fields,
    )


async def accept(
    client: httpx.AsyncClient, org: Org, proposal_id: str, **body: Any
) -> httpx.Response:
    return await client.post(
        f"/v1/proposals/{proposal_id}/accept", json=body or None, headers=org.headers
    )


async def reject(
    client: httpx.AsyncClient, org: Org, proposal_id: str, reason: str | None = None
) -> httpx.Response:
    body = {"reason": reason} if reason is not None else None
    return await client.post(f"/v1/proposals/{proposal_id}/reject", json=body, headers=org.headers)


async def list_proposals(
    client: httpx.AsyncClient, org: Org, campaign_id: str, **params: str
) -> list[dict[str, Any]]:
    response = await client.get(
        f"/v1/campaigns/{campaign_id}/proposals", params=params, headers=org.headers
    )
    assert response.status_code == 200, response.text
    found: list[dict[str, Any]] = response.json()["proposals"]
    return found


async def get_proposal(client: httpx.AsyncClient, org: Org, proposal_id: str) -> dict[str, Any]:
    response = await client.get(f"/v1/proposals/{proposal_id}", headers=org.headers)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def get_campaign(client: httpx.AsyncClient, org: Org, campaign_id: str) -> dict[str, Any]:
    response = await client.get(f"/v1/campaigns/{campaign_id}", headers=org.headers)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def snapshot(rt: Runtime, *, without: tuple[str, ...] = ()) -> dict[str, list[str]]:
    """Every row of every table but `without`, as text: two snapshots are equal exactly when
    nothing in those tables changed."""
    from sqlalchemy import text

    tables: dict[str, list[str]] = {}
    async with rt.sessionmaker() as session:
        for table in Base.metadata.sorted_tables:
            if table.name in without:
                continue
            rows = await session.execute(text(f'SELECT * FROM "{table.name}"'))
            tables[table.name] = sorted(str(tuple(row)) for row in rows)
    return tables
