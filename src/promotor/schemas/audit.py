"""The audit trail (architecture §7; FR-14) and the health check. Frozen."""

import uuid
from datetime import datetime
from typing import Any

from promotor.schemas.common import ResponseModel
from promotor.schemas.enums import ActorType


class AuditEntry(ResponseModel):
    id: uuid.UUID
    campaign_id: uuid.UUID | None
    item_id: uuid.UUID | None
    action: str
    actor_type: ActorType
    actor_ref: str | None
    detail: dict[str, Any]
    at: datetime


class AuditListResponse(ResponseModel):
    entries: list[AuditEntry]


class HealthResponse(ResponseModel):
    status: str
