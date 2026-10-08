"""The actions that the status of an item permits (`console/actions.py`).

The console cannot import the service modules of the api (architecture §3.2, EV-15), so
`actions.py` is a mirror of their rules. These tests pin the mirror to its source: if a rule of
`campaigns/lifecycle.py` changes, a test here fails until the console agrees with it.
"""

import re
from types import SimpleNamespace
from typing import Any

import pytest

from promotor.campaigns import lifecycle
from promotor.console import actions, pages
from promotor.console.actions import Action
from promotor.schemas.enums import ItemKind, ItemStatus

S = ItemStatus


def _item(status: ItemStatus, **changes: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "id": "11111111-1111-1111-1111-111111111111", "kind": ItemKind.SOCIAL, "platform": "x",
        "variant": "mid", "status": status, "content_hash": "a" * 64, "facts_version": 3,
        "approval": None, "scheduled_at": None,
    }  # fmt: skip
    values.update(changes)
    return SimpleNamespace(**values)


def test_the_status_sets_are_those_of_the_lifecycle_module() -> None:
    assert actions.PENDING_STATUSES == lifecycle.PENDING_STATUSES
    assert actions.PAUSABLE_STATUSES == lifecycle.PAUSABLE_STATUSES
    assert actions.APPROVABLE_STATUSES == lifecycle.APPROVABLE_STATUSES
    assert actions.WAITS_FOR_APPROVAL <= actions.APPROVABLE_STATUSES


@pytest.mark.parametrize("status", list(ItemStatus))
def test_each_action_is_permitted_only_where_the_lifecycle_permits_its_transition(
    status: ItemStatus,
) -> None:
    permitted = set(actions.permitted(_item(status)))
    allowed = lifecycle.ALLOWED[status]
    # A transition of the lifecycle module for each action that changes the status.
    assert (Action.CANCEL in permitted) == (S.CANCELLED in allowed)
    assert (Action.PAUSE in permitted) == (S.PAUSED in allowed)
    assert (Action.RESUME in permitted) == (status == S.PAUSED)
    assert (Action.APPROVE in permitted) == (
        status in lifecycle.APPROVABLE_STATUSES and S.APPROVED in allowed
    )
    # An edit and a slot apply to each pending item (`edit_content`, `set_slot`).
    assert (Action.EDIT in permitted) == (status in lifecycle.PENDING_STATUSES)
    assert (Action.SCHEDULE in permitted) == (status in lifecycle.PENDING_STATUSES)
    # "Publish now" needs an approval that stands (`scheduler.set_slot`).
    assert (Action.PUBLISH_NOW in permitted) == (status in lifecycle.PAUSABLE_STATUSES)
    # A final status, and an item that the channel has, permit nothing.
    if not allowed or status == S.PUBLISHING:
        assert permitted == set()


def test_a_failed_item_with_a_valid_approval_can_be_published_again() -> None:
    valid = SimpleNamespace(valid=True)
    failed = _item(S.FAILED, approval=valid)
    assert Action.PUBLISH_NOW in actions.permitted(failed)
    assert actions.primary(failed) == Action.PUBLISH_NOW
    voided = _item(S.FAILED, approval=SimpleNamespace(valid=False))
    assert Action.PUBLISH_NOW not in actions.permitted(voided)
    assert actions.primary(voided) == Action.APPROVE
    # The approval of a different status does not permit it.
    assert Action.PUBLISH_NOW not in actions.permitted(_item(S.DRAFT, approval=valid))


def test_an_item_with_no_content_cannot_be_approved_or_edited() -> None:
    empty = _item(S.DRAFT, content_hash=None)
    assert set(actions.permitted(empty)) == {Action.SCHEDULE, Action.CANCEL}
    assert actions.primary(empty) is None
    assert not actions.waits_for_approval(empty)
    assert actions.waits_for_approval(_item(S.DRAFT))
    assert actions.waits_for_approval(_item(S.NEEDS_REAPPROVAL))
    assert not actions.waits_for_approval(_item(S.FAILED))


@pytest.mark.parametrize("status", list(ItemStatus))
def test_the_poster_has_no_action(status: ItemStatus) -> None:
    poster = _item(status, kind=ItemKind.POSTER, platform=None, variant=None)
    assert actions.permitted(poster) == ()
    assert actions.primary(poster) is None
    assert not lifecycle.is_publishable(poster)  # type: ignore[arg-type]  # it reads `kind` only


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (S.DRAFT, Action.APPROVE),
        (S.NEEDS_REAPPROVAL, Action.APPROVE),
        (S.FAILED, Action.APPROVE),
        (S.PAUSED, Action.RESUME),
        (S.APPROVED, None),
        (S.SCHEDULED, None),
        (S.PUBLISHING, None),
        (S.PUBLISHED, None),
        (S.CANCELLED, None),
    ],
)
def test_there_is_one_primary_action_at_most_and_it_is_permitted(
    status: ItemStatus, expected: Action | None
) -> None:
    item = _item(status)
    assert actions.primary(item) == expected
    assert expected is None or expected in actions.permitted(item)


# --- The page shows exactly these actions -----------------------------------------------------

_ACTION_OF_PATH = {
    "approve": Action.APPROVE, "schedule": Action.SCHEDULE, "publish-now": Action.PUBLISH_NOW,
    "pause": Action.PAUSE, "resume": Action.RESUME, "cancel": Action.CANCEL,
}  # fmt: skip


def _shown(item: SimpleNamespace) -> tuple[set[Action], str]:
    template = pages.environment.from_string(
        '{% from "campaigns/_item.html" import item_actions with context %}'
        "{{ item_actions(campaign, item, tab) }}"
    )
    html: str = template.render(
        campaign=SimpleNamespace(id="22222222-2222-2222-2222-222222222222"),
        item=item,
        tab="x",
        form_token="tok-123",
        local_input=lambda value: "",
        default_time_zone="Europe/Madrid",
    )
    shown = {
        action for path, action in _ACTION_OF_PATH.items() if f'/items/{item.id}/{path}"' in html
    }
    if f'/items/{item.id}#edit"' in html:
        shown.add(Action.EDIT)
    return shown, html


@pytest.mark.parametrize("status", list(ItemStatus))
@pytest.mark.parametrize("approval", [None, True, False])
def test_an_item_shows_only_the_actions_that_its_status_permits(
    status: ItemStatus, approval: bool | None
) -> None:
    item = _item(status, approval=None if approval is None else SimpleNamespace(valid=approval))
    shown, html = _shown(item)
    assert shown == set(actions.permitted(item)), status
    # One primary action at most, and it is the one that `primary` names. The button in a
    # confirmation is not counted: it shows only after the tester opens the confirmation.
    visible = re.sub(r'<div class="confirm-box.*?</div>', "", html, flags=re.DOTALL)
    primary = actions.primary(item)
    found = re.findall(
        r'<(?:button type="submit"|summary) class="(?:button )?primary">([^<]+)<', visible
    )
    words = {Action.APPROVE: "Approve", Action.RESUME: "Resume", Action.PUBLISH_NOW: "Publish now"}
    assert found == ([words[primary]] if primary else []), status
    if not shown:
        assert "<form" not in html and "<button" not in html


def test_the_approve_form_has_the_hash_and_the_facts_version_that_the_page_shows() -> None:
    _, html = _shown(_item(S.DRAFT))
    assert f'<input type="hidden" name="content_hash" value="{"a" * 64}" />' in html
    assert '<input type="hidden" name="facts_version" value="3" />' in html
    assert '<button type="submit" class="primary">Approve</button>' in html


def test_an_action_that_cannot_be_undone_asks_for_a_confirmation() -> None:
    _, html = _shown(_item(S.SCHEDULED))
    # The danger button only opens the confirmation: it has an outline and is not in a form.
    assert '<summary class="button danger">Cancel this item</summary>' in html
    confirmation = html[html.index("Cancel this item") :]
    assert "It will not be published. You cannot undo this." in confirmation
    assert '<button type="submit" class="danger-fill">Cancel the item</button>' in confirmation
    # "Publish now" sends a post before its time, so it has a confirmation too.
    assert '<summary class="button">Publish now</summary>' in html
    assert "You cannot undo this." in html[html.index("Publish now") : html.index("Cancel this")]
