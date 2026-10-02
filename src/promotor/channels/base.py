"""The channel adapter protocol and its types (architecture §11). Frozen.

A new channel is a new module and a registry entry; nothing else changes. Adapters never import
`approvals/`, `scheduler/` or `publisher/`, and only `publisher/pipeline.py` calls `publish`
(architecture §3.2).
"""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from promotor.schemas.content import ItemContent
from promotor.schemas.enums import ChannelName, FailureCode, ItemKind, Platform, Variant

__all__ = [
    "ChannelAdapter",
    "ChannelError",
    "Checkpoint",
    "ConstraintViolation",
    "ItemContent",
    "MemoryCheckpoint",
    "MetricSample",
    "PermanentError",
    "PublishRequest",
    "PublishResult",
    "PublishedRef",
    "TransientError",
]


@dataclass(frozen=True)
class ConstraintViolation:
    """One way a piece of content breaks a platform limit or format (EV-8)."""

    code: str
    message: str
    field: str | None = None


@dataclass(frozen=True)
class PublishRequest:
    """Everything an adapter needs to publish one item.

    `content` is the approved content; the pipeline has already confirmed that it hashes to the
    approval's hash (EV-2). An adapter may apply only the fixed mappings in architecture §5 to it.
    """

    item_id: uuid.UUID
    campaign_id: uuid.UUID
    organisation_id: uuid.UUID
    kind: ItemKind
    platform: Platform | None
    variant: Variant | None
    content: ItemContent
    content_hash: str
    # "<item id>:<version id>": identical for every attempt at this version (EV-6).
    idempotency_key: str
    host_event_ref: str
    # The event payload (architecture §7): title, eventDate, venue and so on.
    event: Mapping[str, Any]
    # The provider list/audience ID an email goes to (D5). None for other channels.
    email_list_id: str | None = None


@dataclass(frozen=True)
class PublishResult:
    """The platform's reference for the published item, and its public URL if it has one."""

    ref: str
    url: str | None = None


@dataclass(frozen=True)
class PublishedRef:
    """A published item, as `fetch_metrics` needs it."""

    item_id: uuid.UUID
    organisation_id: uuid.UUID
    ref: str
    url: str | None
    published_at: datetime


@dataclass(frozen=True)
class MetricSample:
    """Aggregate integers only — never anything about one recipient (D5, EV-10)."""

    source: str
    metrics: Mapping[str, int]
    collected_at: datetime


class Checkpoint(Protocol):
    """Reads and writes a publish attempt's `checkpoint` JSON so a multi-step publish can resume."""

    @property
    def data(self) -> Mapping[str, Any]: ...

    async def save(self, **values: Any) -> None:
        """Merge `values` into the checkpoint and persist it before returning."""
        ...


@dataclass
class MemoryCheckpoint:
    """A `Checkpoint` held in memory, for tests and one-off calls."""

    values: dict[str, Any] = field(default_factory=dict)

    @property
    def data(self) -> Mapping[str, Any]:
        return self.values

    async def save(self, **values: Any) -> None:
        self.values.update(values)


class ChannelError(Exception):
    """Base class for a failed publish."""


class TransientError(ChannelError):
    """The publish may succeed if retried: the item returns to `scheduled` (architecture §10.2)."""


class PermanentError(ChannelError):
    """The publish cannot succeed as it stands: the item becomes `failed` with this code."""

    def __init__(self, failure_code: FailureCode, message: str = "") -> None:
        super().__init__(message or failure_code.value)
        self.failure_code = failure_code


@runtime_checkable
class ChannelAdapter(Protocol):
    channel: ChannelName

    async def validate(self, content: ItemContent) -> list[ConstraintViolation]:
        """Platform limits and formats this content breaks. Called at approval and before
        publishing (EV-8)."""
        ...

    async def publish(self, request: PublishRequest, checkpoint: Checkpoint) -> PublishResult:
        """Publish the item. Raises `TransientError` or `PermanentError` on failure."""
        ...

    async def reconcile(
        self, request: PublishRequest, checkpoint: Checkpoint
    ) -> PublishResult | None:
        """After a crash or timeout: the result if the channel already has the item, else None
        (architecture §10.3)."""
        ...

    async def fetch_metrics(self, published: PublishedRef) -> MetricSample | None:
        """Aggregate metrics for a published item, or None if the channel has none."""
        ...
