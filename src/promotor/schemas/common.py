"""Base classes and shared field types for the API schemas (architecture §7). Frozen."""

import re
from typing import Annotated, Any

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

# Every date-time in a request must carry a UTC offset; a naive one is a 400 (architecture §7).
AwareDatetimeField = AwareDatetime

ShortText = Annotated[str, StringConstraints(min_length=1, max_length=512)]
# The host's reference for an event. It is used as a URL path segment, so it is path-safe.
HostEventRef = Annotated[
    str, StringConstraints(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._~:@-]+$")
]
# A plain web address: `http:` or `https:`, with no white space.
WebUrl = Annotated[str, StringConstraints(max_length=512, pattern=r"^https?://\S+$")]
ContentHash = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


# Postgres `text` and `jsonb` cannot hold a NUL, and an unpaired surrogate is not valid UTF-8.
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def has_unstorable_text(value: Any) -> bool:
    """True if any string in a JSON value — keys included — could not be stored."""
    if isinstance(value, str):
        return _UNSTORABLE.search(value) is not None
    if isinstance(value, dict):
        return any(
            has_unstorable_text(key) or has_unstorable_text(item) for key, item in value.items()
        )
    if isinstance(value, list | tuple):
        return any(has_unstorable_text(item) for item in value)
    return False


class RequestModel(BaseModel):
    """Base for request bodies: unknown fields are rejected (architecture §7, EV-10)."""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _storable_text(cls, data: Any) -> Any:
        # Checked on the raw body, so it also covers free-form values such as item content:
        # a clean `400` instead of a database error.
        if has_unstorable_text(data):
            raise ValueError("text must not contain a NUL or an unpaired surrogate")
        return data


class ResponseModel(BaseModel):
    """Base for response bodies. Built from ORM rows or plain values."""

    model_config = ConfigDict(from_attributes=True)


class ErrorResponse(ResponseModel):
    """The error shape of every non-2xx response (architecture §7)."""

    error: str = Field(description="A stable, machine-readable error code")
    details: Any = None
