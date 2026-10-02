"""Base classes and shared field types for the API schemas (architecture §7). Frozen."""

from typing import Annotated, Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

# Every date-time in a request must carry a UTC offset; a naive one is a 400 (architecture §7).
AwareDatetimeField = AwareDatetime

ShortText = Annotated[str, StringConstraints(min_length=1, max_length=512)]
# The host's reference for an event. It is used as a URL path segment, so it is path-safe.
HostEventRef = Annotated[
    str, StringConstraints(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._~:@-]+$")
]
ContentHash = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class RequestModel(BaseModel):
    """Base for request bodies: unknown fields are rejected (architecture §7, EV-10)."""

    model_config = ConfigDict(extra="forbid")


class ResponseModel(BaseModel):
    """Base for response bodies. Built from ORM rows or plain values."""

    model_config = ConfigDict(from_attributes=True)


class ErrorResponse(ResponseModel):
    """The error shape of every non-2xx response (architecture §7)."""

    error: str = Field(description="A stable, machine-readable error code")
    details: Any = None
