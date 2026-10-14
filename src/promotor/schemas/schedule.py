"""Schedule, pause and kill-switch requests (architecture §7; FR-4, FR-12). Frozen. Used by A.2."""

import uuid
from typing import Self

from pydantic import model_validator

from promotor.schemas.common import AwareDatetimeField, RequestModel, ResponseModel


class ScheduleRequest(RequestModel):
    """Body of `PUT /items/{id}/schedule`: a slot, or publish now."""

    scheduled_at: AwareDatetimeField | None = None
    publish_now: bool = False

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        if self.publish_now == (self.scheduled_at is not None):
            raise ValueError("give either scheduled_at or publish_now, not both")
        return self


class ResumeRequest(RequestModel):
    """Body of `POST /items/{id}/resume`, which is optional: publish the item now, whatever its
    slot (architecture §6)."""

    publish_now: bool = False


class CancelPendingResponse(ResponseModel):
    """Result of a kill switch call: what was cancelled."""

    campaign_ids: list[uuid.UUID]
    cancelled_item_ids: list[uuid.UUID]
