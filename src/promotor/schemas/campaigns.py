"""Campaigns, items, versions and approvals (architecture §7; FR-1 to FR-3). Frozen."""

import uuid
from datetime import datetime
from typing import Annotated, Any

from pydantic import Field, StringConstraints

from promotor.schemas.common import ContentHash, RequestModel, ResponseModel
from promotor.schemas.enums import (
    AssetStatus,
    CampaignStatus,
    EventStatus,
    FailureCode,
    ItemKind,
    ItemOrigin,
    ItemStatus,
    Platform,
    SlotSource,
    Variant,
    VersionSource,
)
from promotor.schemas.events import EventIn

# An opaque provider ID — the pattern rules out an email address being sent in its place (D5).
_ListId = Annotated[
    str, StringConstraints(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._:-]+$")
]
_BrandVoiceExample = Annotated[str, StringConstraints(min_length=1, max_length=5000)]
_TweakHint = Annotated[str, StringConstraints(min_length=1, max_length=500)]


class CampaignOptions(RequestModel):
    brand_voice_examples: list[_BrandVoiceExample] = Field(default_factory=list, max_length=10)


class CampaignCreateRequest(RequestModel):
    """Body of `POST /campaigns`."""

    event: EventIn
    # The email provider's list/audience ID (D5). promo-tor never receives the audience itself.
    email_list_id: _ListId | None = None
    options: CampaignOptions = Field(default_factory=CampaignOptions)


class EditContentRequest(RequestModel):
    """Body of `PUT /items/{id}/content`. `content` is validated against the item's kind."""

    content: dict[str, Any]


class RegenerateRequest(RequestModel):
    """Body of `POST /campaigns/{id}/assets/{asset}/regenerate`."""

    tweak_hint: _TweakHint | None = None
    # Restrict the regeneration to these items of the asset (e.g. one social variant).
    item_ids: list[uuid.UUID] | None = Field(default=None, min_length=1, max_length=50)


class ApproveRequest(RequestModel):
    """Body of `POST /items/{id}/approve`: what the approver saw.

    Both come from the item as it was shown: the hash of its content, and the version of the
    event facts (date, venue, price, title, ticket address) it was shown alongside.
    """

    content_hash: ContentHash
    facts_version: int = Field(ge=1)
    # Publish the item as soon as it is approved, whatever its slot (architecture §6).
    publish_now: bool = False


class ApprovalResponse(ResponseModel):
    id: uuid.UUID
    version_id: uuid.UUID
    content_hash: str
    approved_by: str
    approved_at: datetime
    voided_at: datetime | None
    void_reason: str | None
    # Not voided and bound to the item's current content (architecture §5).
    valid: bool


class VersionResponse(ResponseModel):
    id: uuid.UUID
    item_id: uuid.UUID
    version_no: int
    content: dict[str, Any]
    content_hash: str
    source: VersionSource
    created_by: str | None
    created_at: datetime


class VersionListResponse(ResponseModel):
    versions: list[VersionResponse]


class ItemResponse(ResponseModel):
    id: uuid.UUID
    campaign_id: uuid.UUID
    # The event's current facts version; an approval must name the one the approver saw.
    facts_version: int
    kind: ItemKind
    platform: Platform | None
    variant: Variant | None
    status: ItemStatus
    asset_status: AssetStatus
    asset_error: str | None
    current_version_id: uuid.UUID | None
    version_no: int | None
    content: dict[str, Any] | None
    content_hash: str | None
    depends_on: list[str]
    scheduled_at: datetime | None
    slot_source: SlotSource
    # True if the item waits for a decision because its slot can no longer be used: approving
    # or resuming it is a `409 slot_passed` until staff give a new slot or publish it now.
    slot_passed: bool
    paused_from: ItemStatus | None
    published_ref: str | None
    published_url: str | None
    published_at: datetime | None
    failure_code: FailureCode | None
    failure_detail: str | None
    origin: ItemOrigin
    replaces_item_id: uuid.UUID | None
    # The most recent approval, if any.
    approval: ApprovalResponse | None
    created_at: datetime


class CampaignSummary(ResponseModel):
    id: uuid.UUID
    host_event_ref: str
    event: dict[str, Any]
    event_status: EventStatus
    facts_version: int
    status: CampaignStatus
    email_list_id: str | None
    options: dict[str, Any]
    created_by: str | None
    created_at: datetime
    kill_switch_at: datetime | None


class CampaignResponse(CampaignSummary):
    items: list[ItemResponse]


class CampaignListResponse(ResponseModel):
    campaigns: list[CampaignSummary]
