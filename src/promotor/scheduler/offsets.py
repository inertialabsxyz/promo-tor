"""Default slots (architecture §10.1; FR-4). Owner: Phase A.2."""

from datetime import datetime

from promotor.config import Settings
from promotor.schemas.enums import SlotSource


# Phase A.2 stub — owner implements
def default_slot(
    kind: str,
    variant: str | None,
    *,
    campaign_created_at: datetime,
    event_date: datetime | None,
    settings: Settings,
) -> tuple[datetime | None, SlotSource]:
    """The default slot and its source for an item of this kind and variant."""
    raise NotImplementedError("Phase A.2")
