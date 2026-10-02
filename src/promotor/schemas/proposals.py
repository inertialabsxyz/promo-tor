"""Proposals and their review (architecture §7, §14.4; FR-17, FR-18). Frozen. Used by A.7."""

import uuid
from datetime import datetime
from typing import Annotated, Any

from pydantic import StringConstraints

from promotor.schemas.common import ContentHash, RequestModel, ResponseModel
from promotor.schemas.enums import EventStatus, Platform, ProposalKind, ProposalStatus


class ProposalAcceptRequest(RequestModel):
    """Body of `POST /proposals/{id}/accept`.

    A proposal that carries content must be accepted with the `content_hash` of exactly what is
    being accepted — the proposed content, or the edited `content` sent here (EV-12).
    """

    content_hash: ContentHash | None = None
    content: dict[str, Any] | None = None


class ProposalRejectRequest(RequestModel):
    """Body of `POST /proposals/{id}/reject`."""

    reason: Annotated[str, StringConstraints(min_length=1, max_length=2000)] | None = None


class ProposalResponse(ResponseModel):
    id: uuid.UUID
    campaign_id: uuid.UUID
    agent_run_id: uuid.UUID | None
    kind: ProposalKind
    status: ProposalStatus
    target_item_id: uuid.UUID | None
    replaces_item_id: uuid.UUID | None
    platform: Platform | None
    proposed_content: dict[str, Any] | None
    proposed_content_hash: str | None
    proposed_scheduled_at: datetime | None
    rationale: str
    evidence: dict[str, Any]
    base_version_id: uuid.UUID | None
    base_scheduled_at: datetime | None
    facts_version: int
    event_status: EventStatus
    decided_by: str | None
    decided_at: datetime | None
    reject_reason: str | None
    expire_reason: str | None
    created_at: datetime


class ProposalListResponse(ResponseModel):
    proposals: list[ProposalResponse]
