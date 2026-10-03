"""One agent run: a bounded tool-use loop (architecture §14.3; FR-16, NFR-8). Owner: Phase A.7."""

import asyncio
import json
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy import func, select

from promotor.agent import prompt, tools
from promotor.agent.model import ModelTurn
from promotor.audit import service as audit
from promotor.auth import Actor
from promotor.db.models import AgentRun, Campaign, Event, Proposal
from promotor.db.session import session_scope
from promotor.observability import AGENT_COST_USD, AGENT_RUNS, AGENT_TOKENS, redact_text
from promotor.runtime import Runtime
from promotor.schemas.enums import ActorType, AgentRunStatus, CampaignStatus, EventStatus

log = structlog.get_logger(__name__)

# The most one model response may be. The run's own limit is `Settings.agent_token_budget`.
MAX_RESPONSE_TOKENS = 16000
MAX_ERROR_LENGTH = 500
_STARTABLE = (AgentRunStatus.PENDING.value, AgentRunStatus.RUNNING.value)


@dataclass
class _Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    turns: int = 0

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True)
class _Start:
    system: str
    opening: str


async def run(rt: Runtime, agent_run_id: uuid.UUID) -> None:
    """Drive one run against `rt.agent_model` within the turn, token and wall-clock limits in
    `Settings`. Ends with status `ok`, `timeout`, `budget` or `error`; never raises into the
    worker (EV-14)."""
    usage = _Usage()
    status: AgentRunStatus = AgentRunStatus.ERROR
    error: str | None = None
    try:
        start = await _start(rt, agent_run_id)
        if start is None:
            return
        async with asyncio.timeout(rt.settings.agent_run_timeout_seconds):
            status = await _loop(rt, agent_run_id, start, usage)
    except TimeoutError:
        status, error = AgentRunStatus.TIMEOUT, "the run passed its time limit"
    except asyncio.CancelledError:
        # The worker's own time limit, or a shutdown: record the run before the task ends.
        await asyncio.shield(
            _finish(rt, agent_run_id, AgentRunStatus.TIMEOUT, "the run was stopped", usage)
        )
        raise
    except Exception as exc:
        status = AgentRunStatus.ERROR
        error = redact_text(f"{type(exc).__name__}: {exc}")[:MAX_ERROR_LENGTH]
        log.exception("agent_run_error", agent_run_id=str(agent_run_id))
    await _finish(rt, agent_run_id, status, error, usage)


async def _start(rt: Runtime, agent_run_id: uuid.UUID) -> _Start | None:
    """Mark the run `running` and build its prompts. None if there is nothing to run."""
    async with session_scope(rt.sessionmaker) as session:
        agent_run = await session.scalar(
            select(AgentRun)
            .where(AgentRun.id == agent_run_id, AgentRun.status.in_(_STARTABLE))
            .with_for_update(skip_locked=True)
        )
        if agent_run is None:
            return None
        now = rt.clock.now()
        agent_run.status = AgentRunStatus.RUNNING.value
        agent_run.started_at = agent_run.started_at or now
        campaign = await session.get_one(Campaign, agent_run.campaign_id)
        event = await session.get_one(Event, campaign.event_id)
        if campaign.status != CampaignStatus.ACTIVE or event.status == EventStatus.CANCELLED:
            # Cancelled since the trigger was queued: nothing to review, and no model call.
            agent_run.status = AgentRunStatus.OK.value
            agent_run.finished_at = now
            agent_run.error = "skipped: the campaign is cancelled"
            await _audit(session, agent_run, campaign, _Usage(), proposals=0)
            AGENT_RUNS.labels(outcome=AgentRunStatus.OK.value).inc()
            return None
        rejections = await tools.organisation_rejections(session, campaign.organisation_id)
        return _Start(
            system=prompt.system_prompt(rejections), opening=prompt.run_prompt(agent_run, now)
        )


async def _loop(
    rt: Runtime, agent_run_id: uuid.UUID, start: _Start, usage: _Usage
) -> AgentRunStatus:
    """Call the model, run the tools it asks for, and repeat until it asks for none."""
    settings = rt.settings
    state = tools.RunState()
    messages: list[dict[str, Any]] = [{"role": "user", "content": start.opening}]
    for _ in range(settings.agent_max_turns):
        if usage.total >= settings.agent_token_budget:
            return AgentRunStatus.BUDGET
        turn = await rt.agent_model.respond(
            system=start.system,
            messages=messages,
            tools=tools.tool_specs(),
            max_tokens=MAX_RESPONSE_TOKENS,
        )
        usage.turns += 1
        usage.input_tokens += turn.input_tokens
        usage.output_tokens += turn.output_tokens
        if not turn.tool_calls:
            return AgentRunStatus.OK
        if usage.total >= settings.agent_token_budget:
            # Over budget: the tools this turn asked for are not run.
            return AgentRunStatus.BUDGET
        results = []
        for call in turn.tool_calls:
            # One short transaction per tool call: the run holds no lock while the model thinks.
            async with session_scope(rt.sessionmaker) as session:
                result = await tools.dispatch(
                    rt, session, agent_run_id, call.name, call.input, state=state
                )
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": call.id,
                    "content": json.dumps(result, default=str),
                    "is_error": "error" in result,
                }
            )
        messages.append({"role": "assistant", "content": _assistant_content(turn)})
        messages.append({"role": "user", "content": results})
    # Out of turns with the model still asking for tools.
    return AgentRunStatus.BUDGET


def _assistant_content(turn: ModelTurn) -> list[dict[str, Any]]:
    """The model's turn as it goes back in the next request: the provider's own blocks if the
    model gave them, otherwise the same thing rebuilt from the text and the tool calls."""
    if turn.raw_content:
        return [dict(block) for block in turn.raw_content]
    content: list[dict[str, Any]] = [{"type": "text", "text": turn.text}] if turn.text else []
    content.extend(
        {"type": "tool_use", "id": call.id, "name": call.name, "input": dict(call.input)}
        for call in turn.tool_calls
    )
    return content


def cost_usd(rt: Runtime, usage: _Usage) -> Decimal | None:
    """What the run's tokens cost at the configured prices; None if they are not configured."""
    input_price = rt.settings.agent_input_price_per_mtok
    output_price = rt.settings.agent_output_price_per_mtok
    if input_price is None or output_price is None:
        return None
    cost = (
        Decimal(usage.input_tokens) * Decimal(str(input_price))
        + Decimal(usage.output_tokens) * Decimal(str(output_price))
    ) / Decimal(1_000_000)
    return cost.quantize(Decimal("0.000001"))


async def _finish(
    rt: Runtime, agent_run_id: uuid.UUID, status: AgentRunStatus, error: str | None, usage: _Usage
) -> None:
    """Record the outcome and the token use on the run, with an audit entry (FR-14, NFR-5)."""
    try:
        cost = cost_usd(rt, usage)
        async with session_scope(rt.sessionmaker) as session:
            agent_run = await session.get_one(AgentRun, agent_run_id)
            agent_run.status = status.value
            agent_run.finished_at = rt.clock.now()
            agent_run.model = rt.settings.agent_model
            agent_run.input_tokens = usage.input_tokens
            agent_run.output_tokens = usage.output_tokens
            agent_run.cost_usd = cost
            agent_run.error = error
            campaign = await session.get_one(Campaign, agent_run.campaign_id)
            proposals = await session.scalar(
                select(func.count())
                .select_from(Proposal)
                .where(Proposal.agent_run_id == agent_run.id)
            )
            await _audit(session, agent_run, campaign, usage, proposals=int(proposals or 0))
        AGENT_RUNS.labels(outcome=status.value).inc()
        AGENT_TOKENS.labels(direction="input").inc(usage.input_tokens)
        AGENT_TOKENS.labels(direction="output").inc(usage.output_tokens)
        if cost is not None:
            AGENT_COST_USD.inc(float(cost))
        log.info(
            "agent_run_finished",
            agent_run_id=str(agent_run_id),
            status=status.value,
            turns=usage.turns,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
        )
    except Exception:
        # Nothing an agent run does may fail the worker (EV-14).
        log.exception("agent_run_record_error", agent_run_id=str(agent_run_id))


async def _audit(
    session: Any, agent_run: AgentRun, campaign: Campaign, usage: _Usage, *, proposals: int
) -> None:
    assert agent_run.finished_at is not None
    await audit.record(
        session,
        organisation_id=campaign.organisation_id,
        campaign_id=campaign.id,
        action="agent.run",
        actor=Actor(ActorType.AGENT, str(agent_run.id)),
        at=agent_run.finished_at,
        detail={
            "trigger": agent_run.trigger,
            "status": agent_run.status,
            "model": agent_run.model,
            "turns": usage.turns,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cost_usd": str(agent_run.cost_usd) if agent_run.cost_usd is not None else None,
            "proposals": proposals,
        },
    )
