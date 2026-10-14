"""Pydantic request and response models for the public API (architecture §7). Frozen.

Request models forbid unknown fields. No response model has a credential field (EV-9), and no
model has a field for recipient personal data (EV-10).
"""

from promotor.schemas.audit import AuditEntry, AuditListResponse, HealthResponse
from promotor.schemas.campaigns import (
    ApprovalResponse,
    ApproveRequest,
    CampaignCreateRequest,
    CampaignListResponse,
    CampaignOptions,
    CampaignResponse,
    CampaignSummary,
    EditContentRequest,
    ItemResponse,
    RegenerateRequest,
    VersionListResponse,
    VersionResponse,
)
from promotor.schemas.common import ErrorResponse, RequestModel, ResponseModel
from promotor.schemas.connections import (
    ConnectionListResponse,
    ConnectionResponse,
    EmailConnectionRequest,
    OAuthStartRequest,
    OAuthStartResponse,
)
from promotor.schemas.events import EventChangeRequest, EventChangeResponse, EventIn
from promotor.schemas.proposals import (
    ProposalAcceptRequest,
    ProposalListResponse,
    ProposalRejectRequest,
    ProposalResponse,
)
from promotor.schemas.sales import SalesSnapshotRequest, SalesSnapshotResponse
from promotor.schemas.schedule import CancelPendingResponse, ResumeRequest, ScheduleRequest

REQUEST_MODELS: tuple[type[RequestModel], ...] = (
    CampaignCreateRequest,
    CampaignOptions,
    EventIn,
    EditContentRequest,
    RegenerateRequest,
    ApproveRequest,
    EventChangeRequest,
    ScheduleRequest,
    ResumeRequest,
    EmailConnectionRequest,
    OAuthStartRequest,
    SalesSnapshotRequest,
    ProposalAcceptRequest,
    ProposalRejectRequest,
)

RESPONSE_MODELS: tuple[type[ResponseModel], ...] = (
    ErrorResponse,
    HealthResponse,
    CampaignResponse,
    CampaignSummary,
    CampaignListResponse,
    ItemResponse,
    VersionResponse,
    VersionListResponse,
    ApprovalResponse,
    EventChangeResponse,
    AuditEntry,
    AuditListResponse,
    CancelPendingResponse,
    ConnectionResponse,
    ConnectionListResponse,
    OAuthStartResponse,
    SalesSnapshotResponse,
    ProposalResponse,
    ProposalListResponse,
)

__all__ = [
    "REQUEST_MODELS",
    "RESPONSE_MODELS",
    "ApprovalResponse",
    "ApproveRequest",
    "AuditEntry",
    "AuditListResponse",
    "CampaignCreateRequest",
    "CampaignListResponse",
    "CampaignOptions",
    "CampaignResponse",
    "CampaignSummary",
    "CancelPendingResponse",
    "ConnectionListResponse",
    "ConnectionResponse",
    "EditContentRequest",
    "EmailConnectionRequest",
    "ErrorResponse",
    "EventChangeRequest",
    "EventChangeResponse",
    "EventIn",
    "HealthResponse",
    "ItemResponse",
    "OAuthStartRequest",
    "OAuthStartResponse",
    "ProposalAcceptRequest",
    "ProposalListResponse",
    "ProposalRejectRequest",
    "ProposalResponse",
    "RegenerateRequest",
    "RequestModel",
    "ResponseModel",
    "ResumeRequest",
    "SalesSnapshotRequest",
    "SalesSnapshotResponse",
    "ScheduleRequest",
    "VersionListResponse",
    "VersionResponse",
]
