"""The agent's tools and their dispatcher (architecture §14.3; NFR-8). Owner: Phase A.7.

The dispatcher is the agent's entire capability surface (EV-11): read tools, `regenerate_content`
and `create_proposal`. There are no other tools.

The dispatcher is given three things that reach outside this package, and nothing else: the
read functions of `metrics/`, `proposals.service.create` and the promo-kit client's `regenerate`.
Everything else it reads is a `SELECT` on the run's own campaign. The campaign is always the one
of the agent run — a tool never takes a campaign ID from the model.
"""

import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from promotor.agent.model import ToolSpec
from promotor.api.errors import ApiError
from promotor.db.models import (
    AgentRun,
    Campaign,
    CampaignItem,
    ContentVersion,
    Event,
    MetricSample,
    Proposal,
)
from promotor.metrics.service import item_metrics, sales_pace
from promotor.promokit.client import (
    AssetResult,
    EmailAsset,
    LandingAsset,
    PromoKitClient,
    SocialAsset,
)
from promotor.proposals.service import create as create_proposal
from promotor.runtime import Runtime
from promotor.schemas.enums import (
    AssetName,
    ChannelName,
    ItemKind,
    Platform,
    ProposalKind,
    ProposalStatus,
)

READ_TOOLS: tuple[str, ...] = (
    "get_campaign",
    "get_schedule",
    "get_metrics",
    "get_sales_pace",
    "get_proposal_history",
)
WRITE_TOOLS: tuple[str, ...] = ("regenerate_content", "create_proposal")
TOOL_NAMES: tuple[str, ...] = READ_TOOLS + WRITE_TOOLS

MAX_SAMPLES_PER_ITEM = 8
MAX_SALES_SNAPSHOTS = 30
MAX_HISTORY = 30
MAX_ORGANISATION_REJECTIONS = 20
MAX_HINT_LENGTH = 500


@dataclass(frozen=True)
class Candidate:
    """Content promo-kit wrote in this run, not saved anywhere. A proposal that carries content
    names one of these, so the agent never writes marketing copy itself (D9)."""

    asset: AssetName
    platform: str | None
    variant: str | None
    content: Mapping[str, Any]


@dataclass
class RunState:
    """What one run's tool calls share: the candidates `regenerate_content` returned."""

    candidates: dict[str, Candidate] = field(default_factory=dict)

    def add(self, candidate: Candidate) -> str:
        candidate_id = f"c{len(self.candidates) + 1}"
        self.candidates[candidate_id] = candidate
        return candidate_id


@dataclass(frozen=True)
class _Context:
    rt: Runtime
    session: AsyncSession
    run: AgentRun
    campaign: Campaign
    event: Event
    state: RunState


# --- Arguments --------------------------------------------------------------------------------


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _NoArgs(_Args):
    pass


class _RegenerateArgs(_Args):
    asset: Literal["social", "email", "landing"]
    tweak_hint: str = Field(min_length=1, max_length=MAX_HINT_LENGTH)


class _CreateProposalArgs(_Args):
    kind: ProposalKind
    rationale: str = Field(min_length=1)
    evidence: dict[str, Any] = Field(default_factory=dict)
    target_item_id: uuid.UUID | None = None
    replaces_item_id: uuid.UUID | None = None
    candidate_id: str | None = None
    scheduled_at: AwareDatetime | None = None


_NO_INPUT: dict[str, Any] = {"type": "object", "properties": {}, "additionalProperties": False}

_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        "get_campaign",
        "Read the campaign under review: the event facts, the event status, the current time, "
        "the number of open proposals against the cap, and every item with its ID, status and "
        "content. Call this first.",
        _NO_INPUT,
    ),
    ToolSpec(
        "get_schedule",
        "Read the schedule: each item's slot, where the slot came from, when it was published "
        "or why it failed, together with the current time and the event date.",
        _NO_INPUT,
    ),
    ToolSpec(
        "get_metrics",
        "Read the aggregate metrics collected for each published item (for example views, "
        "likes, opens, clicks), as a time series, oldest first. An item with no samples has "
        "not been measured yet.",
        _NO_INPUT,
    ),
    ToolSpec(
        "get_sales_pace",
        "Read the ticket sales snapshots the host has sent: tickets sold, capacity and the "
        "fraction sold at each time, oldest first.",
        _NO_INPUT,
    ),
    ToolSpec(
        "get_proposal_history",
        "Read every earlier proposal for this campaign with its status, and the reasons staff "
        "of this organisation gave when they rejected proposals — on this and on other "
        "campaigns. Do not raise again what staff rejected.",
        _NO_INPUT,
    ),
    ToolSpec(
        "regenerate_content",
        "Ask promo-kit to write new content for one asset, steered by your hint. Nothing is "
        "saved. The result is a list of candidates, each with a candidate_id; a social result "
        "has one candidate per platform and variant. A proposal that carries content must "
        "name one of these candidates: you never write the content yourself.",
        {
            "type": "object",
            "properties": {
                "asset": {"type": "string", "enum": ["social", "email", "landing"]},
                "tweak_hint": {
                    "type": "string",
                    "description": "One or two sentences that tell promo-kit what to change "
                    "or what the content must say.",
                },
            },
            "required": ["asset", "tweak_hint"],
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        "create_proposal",
        "Raise one proposal for staff to accept or reject. It changes nothing until a member "
        "of staff accepts it. kind=new_post: an additional social post — give candidate_id (a "
        "social candidate) and scheduled_at; give replaces_item_id only when the post replaces "
        "a paused item. kind=rewrite: new content for an unpublished item — give "
        "target_item_id and candidate_id. kind=reschedule: a new time for an unpublished item "
        "— give target_item_id and scheduled_at. kind=pause: hold an approved or scheduled "
        "item — give target_item_id. A published item is never a target.",
        {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": [kind.value for kind in ProposalKind]},
                "rationale": {
                    "type": "string",
                    "description": "Why staff should accept this, in plain words they can "
                    "check against the numbers.",
                },
                "evidence": {
                    "type": "object",
                    "description": "The numbers you relied on, copied from the tool results "
                    "(for example tickets_sold, capacity, views).",
                },
                "target_item_id": {"type": "string", "description": "An item ID."},
                "replaces_item_id": {"type": "string", "description": "An item ID."},
                "candidate_id": {
                    "type": "string",
                    "description": "A candidate_id that regenerate_content returned in this run.",
                },
                "scheduled_at": {
                    "type": "string",
                    "description": "ISO 8601 date-time with a UTC offset, in the future.",
                },
            },
            "required": ["kind", "rationale", "evidence"],
            "additionalProperties": False,
        },
    ),
)


def tool_specs() -> Sequence[ToolSpec]:
    """The specification of every tool in `TOOL_NAMES`, as offered to the model."""
    return _SPECS


# --- Views ------------------------------------------------------------------------------------


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


def enabled_platforms(rt: Runtime) -> list[str]:
    """The social platforms a new post can be proposed for (as `channels.registry` reads them;
    `agent/` does not import `channels/`)."""
    enabled = rt.settings.enabled_channels
    pairs = ((Platform.INSTAGRAM, ChannelName.INSTAGRAM), (Platform.X, ChannelName.X))
    return [
        platform.value
        for platform, channel in pairs
        if rt.settings.fake_channels_only or channel in enabled
    ]


def _content_view(kind: str, content: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """What the agent needs of an item's content: the words, not the page markup."""
    if content is None:
        return None
    if kind == ItemKind.SOCIAL:
        return {"text": content.get("text")}
    if kind == ItemKind.EMAIL:
        return {"subject": content.get("subject")}
    return {
        "meta_title": content.get("meta_title"),
        "meta_description": content.get("meta_description"),
    }


async def _items(ctx: _Context) -> list[tuple[CampaignItem, ContentVersion | None]]:
    rows = await ctx.session.execute(
        select(CampaignItem, ContentVersion)
        .outerjoin(ContentVersion, ContentVersion.id == CampaignItem.current_version_id)
        .where(
            CampaignItem.campaign_id == ctx.campaign.id,
            CampaignItem.kind != ItemKind.POSTER.value,
        )
        .order_by(CampaignItem.created_at, CampaignItem.id)
    )
    return [(item, version) for item, version in rows.all()]


async def _open_proposals(ctx: _Context) -> int:
    count = await ctx.session.scalar(
        select(func.count())
        .select_from(Proposal)
        .where(
            Proposal.campaign_id == ctx.campaign.id,
            Proposal.status == ProposalStatus.OPEN.value,
        )
    )
    return int(count or 0)


# --- Read tools -------------------------------------------------------------------------------


async def _get_campaign(ctx: _Context, args: _NoArgs) -> dict[str, Any]:
    event = ctx.event.payload
    return {
        "campaign_id": str(ctx.campaign.id),
        "campaign_status": ctx.campaign.status,
        "now": _iso(ctx.rt.clock.now()),
        "event": {
            name: event.get(name)
            for name in ("title", "description", "category", "eventDate", "venue", "price")
        },
        "event_status": ctx.event.status,
        "platforms": enabled_platforms(ctx.rt),
        "open_proposals": await _open_proposals(ctx),
        "max_open_proposals": ctx.rt.settings.agent_max_open_proposals,
        "items": [
            {
                "item_id": str(item.id),
                "kind": item.kind,
                "platform": item.platform,
                "variant": item.variant,
                "status": item.status,
                "origin": item.origin,
                "scheduled_at": _iso(item.scheduled_at),
                "published_at": _iso(item.published_at),
                "content": _content_view(item.kind, version.content if version else None),
            }
            for item, version in await _items(ctx)
        ],
    }


async def _get_schedule(ctx: _Context, args: _NoArgs) -> dict[str, Any]:
    return {
        "now": _iso(ctx.rt.clock.now()),
        "event_date": ctx.event.payload.get("eventDate"),
        "event_status": ctx.event.status,
        "kill_switch_at": _iso(ctx.campaign.kill_switch_at),
        "items": [
            {
                "item_id": str(item.id),
                "kind": item.kind,
                "platform": item.platform,
                "variant": item.variant,
                "status": item.status,
                "scheduled_at": _iso(item.scheduled_at),
                "slot_source": item.slot_source,
                "paused_from": item.paused_from,
                "published_at": _iso(item.published_at),
                "published_url": item.published_url,
                "failure_code": item.failure_code,
                "failure_detail": item.failure_detail,
                "replaces_item_id": str(item.replaces_item_id) if item.replaces_item_id else None,
            }
            for item, _ in await _items(ctx)
        ],
    }


async def _get_metrics(ctx: _Context, args: _NoArgs) -> dict[str, Any]:
    samples: dict[uuid.UUID, list[MetricSample]] = {}
    for sample in await item_metrics(ctx.session, ctx.campaign.id):
        samples.setdefault(sample.item_id, []).append(sample)
    return {
        "now": _iso(ctx.rt.clock.now()),
        "items": [
            {
                "item_id": str(item.id),
                "kind": item.kind,
                "platform": item.platform,
                "variant": item.variant,
                "published_at": _iso(item.published_at),
                "samples": [
                    {
                        "collected_at": _iso(sample.collected_at),
                        "source": sample.source,
                        "metrics": sample.metrics,
                    }
                    for sample in samples.get(item.id, [])[-MAX_SAMPLES_PER_ITEM:]
                ],
            }
            for item, _ in await _items(ctx)
            if item.published_at is not None
        ],
    }


async def _get_sales_pace(ctx: _Context, args: _NoArgs) -> dict[str, Any]:
    snapshots = await sales_pace(ctx.session, ctx.event.id)
    return {
        "now": _iso(ctx.rt.clock.now()),
        "event_date": ctx.event.payload.get("eventDate"),
        "event_status": ctx.event.status,
        "milestones": list(ctx.rt.settings.agent_sales_milestones),
        "snapshots": [
            {
                "as_of": _iso(snapshot.as_of),
                "tickets_sold": snapshot.tickets_sold,
                "capacity": snapshot.capacity,
                "fraction_sold": round(snapshot.tickets_sold / snapshot.capacity, 4),
            }
            for snapshot in snapshots[-MAX_SALES_SNAPSHOTS:]
        ],
    }


def _proposal_view(proposal: Proposal) -> dict[str, Any]:
    return {
        "proposal_id": str(proposal.id),
        "kind": proposal.kind,
        "status": proposal.status,
        "target_item_id": str(proposal.target_item_id) if proposal.target_item_id else None,
        "replaces_item_id": str(proposal.replaces_item_id) if proposal.replaces_item_id else None,
        "platform": proposal.platform,
        "proposed_scheduled_at": _iso(proposal.proposed_scheduled_at),
        "proposed_text": (proposal.proposed_content or {}).get("text"),
        "rationale": proposal.rationale,
        "reject_reason": proposal.reject_reason,
        "expire_reason": proposal.expire_reason,
        "created_at": _iso(proposal.created_at),
        "decided_at": _iso(proposal.decided_at),
    }


async def _get_proposal_history(ctx: _Context, args: _NoArgs) -> dict[str, Any]:
    own = (
        await ctx.session.scalars(
            select(Proposal)
            .where(Proposal.campaign_id == ctx.campaign.id)
            .order_by(Proposal.created_at.desc(), Proposal.id)
            .limit(MAX_HISTORY)
        )
    ).all()
    return {
        "open_proposals": sum(1 for proposal in own if proposal.status == ProposalStatus.OPEN),
        "max_open_proposals": ctx.rt.settings.agent_max_open_proposals,
        "proposals": [_proposal_view(proposal) for proposal in reversed(own)],
        "organisation_rejections": await organisation_rejections(
            ctx.session, ctx.campaign.organisation_id
        ),
    }


async def organisation_rejections(
    session: AsyncSession, organisation_id: uuid.UUID
) -> list[dict[str, Any]]:
    """The reasons staff of the organisation gave for rejecting proposals, newest first
    (FR-18). Also read by the runner for the system prompt."""
    rejected = (
        await session.scalars(
            select(Proposal)
            .join(Campaign, Campaign.id == Proposal.campaign_id)
            .where(
                Campaign.organisation_id == organisation_id,
                Proposal.status == ProposalStatus.REJECTED.value,
                Proposal.reject_reason.is_not(None),
            )
            .order_by(Proposal.decided_at.desc(), Proposal.id)
            .limit(MAX_ORGANISATION_REJECTIONS)
        )
    ).all()
    return [
        {
            "kind": proposal.kind,
            "platform": proposal.platform,
            "reason": proposal.reject_reason,
            "rejected_at": _iso(proposal.decided_at),
        }
        for proposal in rejected
    ]


# --- Write tools ------------------------------------------------------------------------------


def _candidates(result: AssetResult) -> list[Candidate]:
    if isinstance(result, SocialAsset):
        return [
            Candidate(AssetName.SOCIAL, entry.platform, entry.variant, {"text": entry.text})
            for entry in result.variants
        ]
    if isinstance(result, EmailAsset):
        return [
            Candidate(
                AssetName.EMAIL,
                None,
                None,
                {"subject": result.subject, "body_html": result.bodyHtml},
            )
        ]
    if isinstance(result, LandingAsset):
        return [
            Candidate(
                AssetName.LANDING,
                None,
                None,
                {
                    "meta_title": result.metaTitle,
                    "meta_description": result.metaDescription,
                    "body_html": result.bodyHtml,
                    "json_ld": result.jsonLd,
                },
            )
        ]
    return []


async def _regenerate_content(ctx: _Context, args: _RegenerateArgs) -> dict[str, Any]:
    """Call promo-kit's regenerate and return the candidates. Nothing is saved."""
    asset = AssetName(args.asset)
    result = await PromoKitClient.from_runtime(ctx.rt).regenerate(
        asset,
        ctx.event.payload,
        tweak_hint=args.tweak_hint,
        platforms=enabled_platforms(ctx.rt),
        brand_voice_examples=ctx.campaign.options.get("brand_voice_examples", []),
    )
    if result.status != "ok":
        return {"error": "promokit_asset_error", "details": result.message}
    return {
        "asset": asset.value,
        "candidates": [
            {
                "candidate_id": ctx.state.add(candidate),
                "platform": candidate.platform,
                "variant": candidate.variant,
                "content": _content_view(asset.value, candidate.content),
            }
            for candidate in _candidates(result)
        ],
    }


async def _create_proposal(ctx: _Context, args: _CreateProposalArgs) -> dict[str, Any]:
    candidate: Candidate | None = None
    if args.candidate_id is not None:
        candidate = ctx.state.candidates.get(args.candidate_id)
        if candidate is None:
            return {
                "error": "unknown_candidate",
                "details": "content must be a candidate that regenerate_content returned "
                "in this run",
            }
    if args.kind == ProposalKind.NEW_POST and candidate is not None:
        if candidate.asset != AssetName.SOCIAL:
            return {"error": "wrong_candidate", "details": "a new post needs a social candidate"}
    if args.kind == ProposalKind.REWRITE and candidate is not None:
        target = (
            await ctx.session.get(CampaignItem, args.target_item_id)
            if args.target_item_id
            else None
        )
        if (
            target is not None
            and target.campaign_id == ctx.campaign.id
            and (
                target.kind != candidate.asset.value
                or (target.kind == ItemKind.SOCIAL and target.platform != candidate.platform)
            )
        ):
            return {
                "error": "wrong_candidate",
                "details": "the candidate must be for the target's asset and platform",
            }
    new_post = args.kind == ProposalKind.NEW_POST
    proposal = await create_proposal(
        ctx.rt,
        ctx.session,
        campaign_id=ctx.campaign.id,
        agent_run_id=ctx.run.id,
        kind=args.kind,
        rationale=args.rationale,
        evidence=args.evidence,
        target_item_id=args.target_item_id,
        replaces_item_id=args.replaces_item_id,
        platform=(
            Platform(candidate.platform)
            if new_post and candidate is not None and candidate.platform
            else None
        ),
        proposed_content=candidate.content if candidate is not None else None,
        proposed_scheduled_at=args.scheduled_at,
    )
    return {
        "proposal_id": str(proposal.id),
        "status": proposal.status,
        "open_proposals": await _open_proposals(ctx),
        "max_open_proposals": ctx.rt.settings.agent_max_open_proposals,
    }


# --- Dispatcher -------------------------------------------------------------------------------

_Handler = Callable[[_Context, Any], Awaitable[dict[str, Any]]]

_HANDLERS: dict[str, tuple[type[_Args], _Handler]] = {
    "get_campaign": (_NoArgs, _get_campaign),
    "get_schedule": (_NoArgs, _get_schedule),
    "get_metrics": (_NoArgs, _get_metrics),
    "get_sales_pace": (_NoArgs, _get_sales_pace),
    "get_proposal_history": (_NoArgs, _get_proposal_history),
    "regenerate_content": (_RegenerateArgs, _regenerate_content),
    "create_proposal": (_CreateProposalArgs, _create_proposal),
}


async def dispatch(
    rt: Runtime,
    session: AsyncSession,
    agent_run_id: uuid.UUID,
    name: str,
    arguments: Mapping[str, Any],
    *,
    state: RunState | None = None,
) -> Mapping[str, Any]:
    """Run one tool call for an agent run and return its JSON result. An unknown tool name is
    refused.

    A refusal — an unknown tool, bad arguments, a rule of the proposals service — is returned
    as `{"error": ...}` for the model to read, and leaves nothing behind.
    """
    entry = _HANDLERS.get(name)
    if entry is None:
        return {"error": "unknown_tool", "details": {"allowed": list(TOOL_NAMES)}}
    args_model, handler = entry
    try:
        args = args_model.model_validate(dict(arguments))
    except ValidationError as exc:
        return {
            "error": "invalid_arguments",
            "details": [
                {"loc": list(error["loc"]), "msg": error["msg"]}
                for error in exc.errors(
                    include_url=False, include_context=False, include_input=False
                )
            ],
        }
    run = await session.get_one(AgentRun, agent_run_id)
    campaign = await session.get_one(Campaign, run.campaign_id)
    event = await session.get_one(Event, campaign.event_id)
    ctx = _Context(rt, session, run, campaign, event, state if state is not None else RunState())
    try:
        # In a savepoint, so a refused call leaves nothing behind.
        async with session.begin_nested():
            return await handler(ctx, args)
    except ApiError as exc:
        return {"error": exc.code, "details": exc.details}
