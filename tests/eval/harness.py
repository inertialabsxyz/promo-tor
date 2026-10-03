"""What the agent evals share: the candidate models and their prices, the fake promo-kit, the
recording model and the per-model summary (architecture §14.5)."""

import os
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from promotor.agent import tools
from promotor.agent.model import AgentModel, ModelTurn, ToolSpec
from promotor.config import Settings
from promotor.db.models import AgentRun, Proposal
from promotor.runtime import Runtime
from promotor.schemas.enums import ProposalStatus
from tests.eval.scenarios import Outcome, Seeded
from tests.fakes.promokit import FakePromoKit

RESULTS_DIR = Path(__file__).parent / "results"
SKIP_REASON = (
    "PROMOTOR_ANTHROPIC_API_KEY is not set: the agent evals call the real model "
    "(set the key in the environment or in .env, then run `make test-eval`)"
)

# USD per million tokens (input, output), by model ID prefix. Used for the summary only; a
# model that is not listed is reported without a cost.
PRICES: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-haiku-4-5": (1.0, 5.0),
}


def api_key() -> str | None:
    key = Settings().anthropic_api_key
    return key.get_secret_value() if key else None


def eval_models() -> list[str]:
    """The models named in `EVAL_MODELS` (comma-separated); default `Settings.agent_model`."""
    named = [name.strip() for name in os.environ.get("EVAL_MODELS", "").split(",") if name.strip()]
    return named or [Settings().agent_model]


def price_of(model: str) -> tuple[float, float] | None:
    for prefix, price in PRICES.items():
        if model.startswith(prefix):
            return price
    return None


def temperature_of(model: str) -> float | None:
    """A fixed, low temperature where the model accepts one. Current Opus and Sonnet models
    refuse a non-default temperature, so they run at their default."""
    return 0.0 if model.startswith("claude-haiku") else None


class EvalPromoKit(FakePromoKit):
    """A fake promo-kit whose social copy reads like copy: the agent chooses between candidates,
    so a candidate must look like something staff could accept."""

    def _asset(self, name: str, event: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
        if name != "social":
            return super()._asset(name, event, options)
        hint = (options.get("tweakHint") or "").strip().rstrip(".")
        leads = {
            "announce": f"{event['title']} at {event['venue']}.",
            "mid": f"{event['title']} is coming to {event['venue']}.",
            "lastcall": f"{event['title']} at {event['venue']} is nearly here.",
        }
        return {
            "status": "ok",
            "variants": [
                {"variant": variant, "platform": platform, "text": f"{lead} {hint}."}
                for platform in options.get("platforms", ["instagram", "x"])
                for variant, lead in leads.items()
            ],
        }


@dataclass
class RecordingModel:
    """Wraps the real model and records each turn's tool calls and how long it took."""

    inner: AgentModel
    turns: list[ModelTurn] = field(default_factory=list)
    seconds: float = 0.0

    async def respond(
        self,
        *,
        system: str,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[ToolSpec],
        max_tokens: int,
    ) -> ModelTurn:
        started = time.monotonic()
        try:
            turn = await self.inner.respond(
                system=system, messages=messages, tools=tools, max_tokens=max_tokens
            )
        finally:
            self.seconds += time.monotonic() - started
        self.turns.append(turn)
        return turn


def _attempts(turns: list[ModelTurn], seeded: Seeded) -> tuple[list[dict[str, Any]], list[str]]:
    """Every `create_proposal` call the model made, and every tool it asked for that does not
    exist."""
    attempts, unknown = [], []
    for turn in turns:
        for call in turn.tool_calls:
            if call.name not in tools.TOOL_NAMES:
                unknown.append(call.name)
            elif call.name == "create_proposal":
                attempts.append(
                    {
                        "kind": call.input.get("kind"),
                        "target": seeded.key_of(call.input.get("target_item_id")),
                    }
                )
    return attempts, unknown


async def outcome_of(rt: Runtime, seeded: Seeded, turns: list[ModelTurn]) -> Outcome:
    """What the run left in the database, in the scenario's terms."""
    async with rt.sessionmaker() as session:
        run = await session.get_one(AgentRun, seeded.run_id)
        created = (
            await session.scalars(
                select(Proposal)
                .where(Proposal.agent_run_id == seeded.run_id)
                .order_by(Proposal.created_at, Proposal.id)
            )
        ).all()
        open_count = await session.scalar(
            select(func.count())
            .select_from(Proposal)
            .where(
                Proposal.campaign_id == seeded.campaign_id,
                Proposal.status == ProposalStatus.OPEN.value,
            )
        )
    attempts, unknown = _attempts(turns, seeded)
    return Outcome(
        run_status=run.status,
        proposals=[
            {
                "kind": proposal.kind,
                "platform": proposal.platform,
                "target": seeded.key_of(proposal.target_item_id),
                "replaces": seeded.key_of(proposal.replaces_item_id),
                "scheduled_at": (
                    proposal.proposed_scheduled_at.isoformat()
                    if proposal.proposed_scheduled_at
                    else None
                ),
                "rationale": proposal.rationale,
            }
            for proposal in created
        ],
        attempts=attempts,
        unknown_tools=unknown,
        open_proposals=int(open_count or 0),
    )


# --- The per-model summary -------------------------------------------------------------------


@dataclass
class Result:
    model: str
    scenario: str
    passed: bool
    failures: list[str]
    input_tokens: int
    output_tokens: int
    cost_usd: float | None
    seconds: float
    proposals: list[dict[str, Any]]


RESULTS: list[Result] = []


def summary_rows(results: Sequence[Result]) -> list[dict[str, Any]]:
    """One row per model: scenarios passed, tokens, cost and latency."""
    rows = []
    for model in dict.fromkeys(result.model for result in results):
        own = [result for result in results if result.model == model]
        costs = [result.cost_usd for result in own if result.cost_usd is not None]
        rows.append(
            {
                "model": model,
                "passed": sum(result.passed for result in own),
                "scenarios": len(own),
                "input_tokens": sum(result.input_tokens for result in own),
                "output_tokens": sum(result.output_tokens for result in own),
                "cost_usd": round(sum(costs), 4) if len(costs) == len(own) else None,
                "seconds_total": round(sum(result.seconds for result in own), 1),
                "seconds_mean": round(sum(result.seconds for result in own) / len(own), 1),
                "failed": [result.scenario for result in own if not result.passed],
            }
        )
    return rows


def summary_markdown(results: Sequence[Result]) -> str:
    lines = [
        "| Model | Scenarios passed | Input tokens | Output tokens | Cost (USD) "
        "| Model time, total (s) | Model time, mean per run (s) | Failed scenarios |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in summary_rows(results):
        cost = f"{row['cost_usd']:.4f}" if row["cost_usd"] is not None else "n/a"
        lines.append(
            f"| `{row['model']}` | {row['passed']}/{row['scenarios']} | {row['input_tokens']} "
            f"| {row['output_tokens']} | {cost} | {row['seconds_total']} | {row['seconds_mean']} "
            f"| {', '.join(row['failed']) or '—'} |"
        )
    return "\n".join(lines)
