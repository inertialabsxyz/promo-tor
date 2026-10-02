"""Proposals: create, accept, reject, expire (architecture §14.4; FR-17 to FR-19). Owner: Phase A.7.

`agent/` may import only `create` from this module (architecture §3.2).
"""

import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from promotor.auth import Actor
from promotor.db.models import Proposal
from promotor.runtime import Runtime
from promotor.schemas.enums import Platform, ProposalKind, ProposalStatus


# Phase A.7 stub — owner implements
async def create(
    rt: Runtime,
    session: AsyncSession,
    *,
    campaign_id: uuid.UUID,
    agent_run_id: uuid.UUID,
    kind: ProposalKind,
    rationale: str,
    evidence: Mapping[str, Any],
    target_item_id: uuid.UUID | None = None,
    replaces_item_id: uuid.UUID | None = None,
    platform: Platform | None = None,
    proposed_content: Mapping[str, Any] | None = None,
    proposed_scheduled_at: datetime | None = None,
) -> Proposal:
    """Record a proposal with a snapshot of what it was based on. Refused if the campaign is at
    its open-proposal cap or the target is published."""
    raise NotImplementedError("Phase A.7")


# Phase A.7 stub — owner implements
async def get(
    rt: Runtime, session: AsyncSession, organisation_id: uuid.UUID, proposal_id: uuid.UUID
) -> Proposal:
    raise NotImplementedError("Phase A.7")


# Phase A.7 stub — owner implements
async def list_for_campaign(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    campaign_id: uuid.UUID,
    *,
    status: ProposalStatus | None = None,
) -> Sequence[Proposal]:
    raise NotImplementedError("Phase A.7")


# Phase A.7 stub — owner implements
async def accept(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    proposal_id: uuid.UUID,
    *,
    content_hash: str | None,
    content: Mapping[str, Any] | None,
    actor: Actor,
) -> Proposal:
    """Apply a fresh proposal as the acting user; a stale one is a `409` (EV-12, EV-13).

    Content is approved through `approvals.approve` with the proposal's `facts_version`, and
    with `allow_sold_out=True`: acceptance is the only way to approve on a sold-out event."""
    raise NotImplementedError("Phase A.7")


# Phase A.7 stub — owner implements
async def reject(
    rt: Runtime,
    session: AsyncSession,
    organisation_id: uuid.UUID,
    proposal_id: uuid.UUID,
    *,
    reason: str | None,
    actor: Actor,
) -> Proposal:
    raise NotImplementedError("Phase A.7")


# Phase A.7 stub — owner implements
async def expire_stale(rt: Runtime, now: datetime) -> None:
    """Periodic task: mark open proposals that are no longer fresh as `expired`."""
    raise NotImplementedError("Phase A.7")
