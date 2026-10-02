"""The X channel: `POST /2/tweets` with OAuth 2.0 user context.

Architecture §11. Owner: Phase A.5.
"""

from promotor.channels.base import (
    Checkpoint,
    ConstraintViolation,
    ItemContent,
    MetricSample,
    PublishedRef,
    PublishRequest,
    PublishResult,
)
from promotor.runtime import Runtime
from promotor.schemas.enums import ChannelName


class XAdapter:
    channel = ChannelName.X

    def __init__(self, rt: Runtime) -> None:
        self.rt = rt

    # Phase A.5 stub — owner implements
    async def validate(self, content: ItemContent) -> list[ConstraintViolation]:
        raise NotImplementedError("Phase A.5")

    # Phase A.5 stub — owner implements
    async def publish(self, request: PublishRequest, checkpoint: Checkpoint) -> PublishResult:
        raise NotImplementedError("Phase A.5")

    # Phase A.5 stub — owner implements
    async def reconcile(
        self, request: PublishRequest, checkpoint: Checkpoint
    ) -> PublishResult | None:
        raise NotImplementedError("Phase A.5")

    # Phase A.5 stub — owner implements
    async def fetch_metrics(self, published: PublishedRef) -> MetricSample | None:
        raise NotImplementedError("Phase A.5")
