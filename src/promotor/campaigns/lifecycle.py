"""Item status transitions (architecture §6).

Every status change goes through this module. Later phases call it and do not edit it.

```
draft ──approve──▶ approved ──slot set──▶ scheduled ──due──▶ publishing ──▶ published
  ▲                   │                      │                    └──────▶ failed
  └──── edit ─────────┴──────────────────────┘
needs_reapproval ◀── fact change (any unpublished item)
cancelled ◀── cancel (any unpublished item)
paused ◀── pause / sold-out (approved or scheduled) ──resume──▶ the status it was paused from
```

The functions change the item in memory; the caller's session flushes it. They do not void
approvals, write audit records or notify the host — the calling service does.
"""

from datetime import datetime

from promotor.api.errors import Conflict
from promotor.db.models import CampaignItem
from promotor.schemas.enums import FailureCode, ItemKind, ItemStatus

S = ItemStatus

# `published` and `cancelled` are final. `publishing` is in the channel's hands: it only ever
# moves to `published`, `failed`, or back to `scheduled` for a retry.
ALLOWED: dict[ItemStatus, frozenset[ItemStatus]] = {
    S.DRAFT: frozenset({S.APPROVED, S.NEEDS_REAPPROVAL, S.CANCELLED}),
    S.NEEDS_REAPPROVAL: frozenset({S.DRAFT, S.APPROVED, S.CANCELLED}),
    S.APPROVED: frozenset({S.SCHEDULED, S.DRAFT, S.NEEDS_REAPPROVAL, S.PAUSED, S.CANCELLED}),
    S.SCHEDULED: frozenset(
        {S.PUBLISHING, S.APPROVED, S.DRAFT, S.NEEDS_REAPPROVAL, S.PAUSED, S.FAILED, S.CANCELLED}
    ),
    S.PUBLISHING: frozenset({S.PUBLISHED, S.FAILED, S.SCHEDULED}),
    S.PAUSED: frozenset({S.APPROVED, S.SCHEDULED, S.DRAFT, S.NEEDS_REAPPROVAL, S.CANCELLED}),
    S.FAILED: frozenset({S.DRAFT, S.APPROVED, S.SCHEDULED, S.NEEDS_REAPPROVAL, S.CANCELLED}),
    S.PUBLISHED: frozenset(),
    S.CANCELLED: frozenset(),
}

# "Unpublished" in architecture §5, §6 and §8.1: an item a fact change, an edit or a cancellation
# still applies to. It excludes what is already out (`published`), what is being sent right now
# (`publishing`) and what is final (`cancelled`).
PENDING_STATUSES: frozenset[ItemStatus] = frozenset(
    {S.DRAFT, S.NEEDS_REAPPROVAL, S.APPROVED, S.SCHEDULED, S.PAUSED, S.FAILED}
)
PAUSABLE_STATUSES: frozenset[ItemStatus] = frozenset({S.APPROVED, S.SCHEDULED})
APPROVABLE_STATUSES: frozenset[ItemStatus] = frozenset({S.DRAFT, S.NEEDS_REAPPROVAL, S.FAILED})


class InvalidTransition(Conflict):
    """`409`: the item's status does not allow this change."""

    def __init__(self, item: CampaignItem, to: ItemStatus) -> None:
        super().__init__(
            "invalid_transition",
            {"item_id": str(item.id), "from": item.status, "to": to.value},
        )


def status_of(item: CampaignItem) -> ItemStatus:
    return ItemStatus(item.status)


def is_publishable(item: CampaignItem) -> bool:
    """False for the `poster` asset row, which is never approved or published."""
    return item.kind != ItemKind.POSTER


def is_pending(item: CampaignItem) -> bool:
    """True for an unpublished item that can still be edited, voided or cancelled."""
    return is_publishable(item) and status_of(item) in PENDING_STATUSES


def can_transition(item: CampaignItem, to: ItemStatus) -> bool:
    return is_publishable(item) and to in ALLOWED[status_of(item)]


def transition(item: CampaignItem, to: ItemStatus) -> None:
    """Move the item to `to`, or raise `InvalidTransition`."""
    if not can_transition(item, to):
        raise InvalidTransition(item, to)
    if to != S.PAUSED:
        item.paused_from = None
    if to != S.FAILED:
        item.failure_code = None
        item.failure_detail = None
    item.status = to.value


def mark_approved(item: CampaignItem) -> None:
    """`draft`, `needs_reapproval` or `failed` → `approved`."""
    transition(item, S.APPROVED)


def mark_scheduled(item: CampaignItem) -> None:
    """→ `scheduled`: the item has a valid approval and a slot. The caller sets `scheduled_at`."""
    if item.scheduled_at is None:
        raise InvalidTransition(item, S.SCHEDULED)
    transition(item, S.SCHEDULED)


def mark_unscheduled(item: CampaignItem) -> None:
    """`scheduled` → `approved`: the slot was removed or has passed; the approval still stands."""
    transition(item, S.APPROVED)


def mark_publishing(item: CampaignItem) -> None:
    """`scheduled` → `publishing`: the pipeline has claimed the item."""
    transition(item, S.PUBLISHING)


def mark_published(item: CampaignItem, *, ref: str, url: str | None, now: datetime) -> None:
    """`publishing` → `published`, recording the platform's reference and URL."""
    transition(item, S.PUBLISHED)
    item.published_ref = ref
    item.published_url = url
    item.published_at = now


def mark_failed(item: CampaignItem, code: FailureCode, detail: str | None = None) -> None:
    """`scheduled` or `publishing` → `failed`, with a failure code."""
    transition(item, S.FAILED)
    item.failure_code = code.value
    item.failure_detail = detail


def return_to_scheduled(item: CampaignItem) -> None:
    """`publishing` → `scheduled`: a transient error; the next tick retries."""
    transition(item, S.SCHEDULED)


def return_to_draft(item: CampaignItem) -> None:
    """An edit: any pending item → `draft`. A no-op for an item that is already `draft`."""
    if status_of(item) != S.DRAFT:
        transition(item, S.DRAFT)


def mark_needs_reapproval(item: CampaignItem) -> None:
    """A fact change: any pending item → `needs_reapproval`."""
    if status_of(item) != S.NEEDS_REAPPROVAL:
        transition(item, S.NEEDS_REAPPROVAL)


def cancel(item: CampaignItem) -> None:
    """Any pending item → `cancelled`. Final."""
    transition(item, S.CANCELLED)


def pause(item: CampaignItem) -> None:
    """`approved` or `scheduled` → `paused`, remembering where it was."""
    paused_from = status_of(item)
    transition(item, S.PAUSED)
    item.paused_from = paused_from.value


def resume(item: CampaignItem) -> ItemStatus:
    """`paused` → the status it was paused from. Returns that status."""
    if status_of(item) != S.PAUSED or item.paused_from is None:
        raise InvalidTransition(item, S.APPROVED)
    resumed = ItemStatus(item.paused_from)
    transition(item, resumed)
    return resumed
