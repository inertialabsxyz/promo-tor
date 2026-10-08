"""The actions that the status of an item permits (architecture §6, §20.3).

The console shows only these actions for an item. This module is a mirror of the rules of the
api: `campaigns/lifecycle.py` (the transitions), `approvals/service.py` (approve),
`scheduler/service.py` (the slot, "publish now") and `campaigns/service.py` (the edit). The
console cannot import those modules (architecture §3.2, EV-15), so
`tests/unit/test_console_actions.py` pins each rule here to its source, and
`tests/console/test_campaign_tabs.py` proves that the api refuses each action that a page does
not show.

The api is still the judge (architecture §6). A page can be older than the item, so an action
that is shown can be refused: the console then shows the error code of the api, as before.
"""

from enum import StrEnum
from typing import Any

from promotor.schemas.enums import ItemKind, ItemStatus

S = ItemStatus

# `lifecycle.PENDING_STATUSES`: an item that an edit, a slot or a cancellation still applies to.
PENDING_STATUSES: frozenset[ItemStatus] = frozenset(
    {S.DRAFT, S.NEEDS_REAPPROVAL, S.APPROVED, S.SCHEDULED, S.PAUSED, S.FAILED}
)
# `lifecycle.PAUSABLE_STATUSES`: also the statuses that "publish now" accepts.
PAUSABLE_STATUSES: frozenset[ItemStatus] = frozenset({S.APPROVED, S.SCHEDULED})
# `lifecycle.APPROVABLE_STATUSES`.
APPROVABLE_STATUSES: frozenset[ItemStatus] = frozenset({S.DRAFT, S.NEEDS_REAPPROVAL, S.FAILED})
# An item in one of these statuses waits for an approval before it can be published.
WAITS_FOR_APPROVAL: frozenset[ItemStatus] = frozenset({S.DRAFT, S.NEEDS_REAPPROVAL})


class Action(StrEnum):
    """One action on an item. The order here is the order on the page."""

    APPROVE = "approve"
    RESUME = "resume"
    EDIT = "edit"
    SCHEDULE = "schedule"
    PAUSE = "pause"
    PUBLISH_NOW = "publish_now"
    CANCEL = "cancel"


def _status(item: Any) -> ItemStatus:
    return ItemStatus(getattr(item.status, "value", item.status))


def _is_poster(item: Any) -> bool:
    return str(getattr(item.kind, "value", item.kind)) == ItemKind.POSTER.value


def _has_valid_approval(item: Any) -> bool:
    approval = getattr(item, "approval", None)
    return approval is not None and bool(approval.valid)


def permitted(item: Any) -> tuple[Action, ...]:
    """The actions that the api accepts for this item now, in the order of the page.

    The poster is never approved, planned or published, so it has no action here."""
    if _is_poster(item):
        return ()
    status = _status(item)
    has_content = bool(getattr(item, "content_hash", None))
    pending = status in PENDING_STATUSES
    # A failed item whose approval still stands can be sent again with no new approval.
    retryable = status == S.FAILED and _has_valid_approval(item)
    allowed = {
        Action.APPROVE: status in APPROVABLE_STATUSES and has_content,
        Action.RESUME: status == S.PAUSED,
        Action.EDIT: pending and has_content,
        Action.SCHEDULE: pending,
        Action.PAUSE: status in PAUSABLE_STATUSES,
        Action.PUBLISH_NOW: status in PAUSABLE_STATUSES or retryable,
        Action.CANCEL: pending,
    }
    return tuple(action for action in Action if allowed[action])


def primary(item: Any) -> Action | None:
    """The one action that the tester most probably does next, or `None`.

    An item that waits for an approval: approve it. A paused item: resume it. A failed item:
    send it again if its approval still stands, otherwise approve it again."""
    actions = permitted(item)
    status = _status(item)
    if Action.RESUME in actions:
        return Action.RESUME
    if status == S.FAILED and Action.PUBLISH_NOW in actions:
        return Action.PUBLISH_NOW
    if Action.APPROVE in actions:
        return Action.APPROVE
    return None


def waits_for_approval(item: Any) -> bool:
    """True for an item that has content and is not approved: the tester must look at it."""
    return (
        not _is_poster(item)
        and _status(item) in WAITS_FOR_APPROVAL
        and Action.APPROVE in (permitted(item))
    )
