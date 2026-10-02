"""Sales pace intake (architecture §7, §14.1; FR-15). Frozen. Used by A.7.

Aggregate counts only: unknown fields are rejected, so no purchaser data can be sent (EV-10).
"""

import uuid
from datetime import datetime
from typing import Self

from pydantic import Field, model_validator

from promotor.schemas.common import AwareDatetimeField, RequestModel, ResponseModel


class SalesSnapshotRequest(RequestModel):
    """Body of the signed `POST /events/{host_event_ref}/sales` webhook."""

    tickets_sold: int = Field(ge=0, le=10_000_000)
    capacity: int = Field(gt=0, le=10_000_000)
    as_of: AwareDatetimeField

    @model_validator(mode="after")
    def _sold_within_capacity(self) -> Self:
        if self.tickets_sold > self.capacity:
            raise ValueError("tickets_sold cannot exceed capacity")
        return self


class SalesSnapshotResponse(ResponseModel):
    id: uuid.UUID
    tickets_sold: int
    capacity: int
    as_of: datetime
