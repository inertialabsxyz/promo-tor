"""Item status transitions (architecture §6)."""

import uuid
from datetime import UTC, datetime

import pytest

from promotor.campaigns import lifecycle
from promotor.campaigns.lifecycle import InvalidTransition
from promotor.db.models import CampaignItem
from promotor.schemas.enums import FailureCode, ItemStatus

NOW = datetime(2026, 10, 2, 9, 0, tzinfo=UTC)


def _item(status: str = "draft", kind: str = "social") -> CampaignItem:
    return CampaignItem(id=uuid.uuid4(), campaign_id=uuid.uuid4(), kind=kind, status=status)


def test_the_happy_path() -> None:
    item = _item()
    lifecycle.mark_approved(item)
    assert item.status == "approved"
    item.scheduled_at = NOW
    lifecycle.mark_scheduled(item)
    lifecycle.mark_publishing(item)
    lifecycle.mark_published(item, ref="123", url="https://x.test/123", now=NOW)
    assert item.status == "published"
    assert (item.published_ref, item.published_url, item.published_at) == (
        "123",
        "https://x.test/123",
        NOW,
    )


def test_scheduled_needs_a_slot() -> None:
    item = _item("approved")
    with pytest.raises(InvalidTransition):
        lifecycle.mark_scheduled(item)


def test_a_draft_cannot_be_scheduled_or_published() -> None:
    for target in (ItemStatus.SCHEDULED, ItemStatus.PUBLISHING, ItemStatus.PUBLISHED):
        with pytest.raises(InvalidTransition) as raised:
            lifecycle.transition(_item("draft"), target)
        assert raised.value.status_code == 409


@pytest.mark.parametrize("status", ["published", "cancelled"])
def test_published_and_cancelled_are_final(status: str) -> None:
    for target in ItemStatus:
        assert not lifecycle.can_transition(_item(status), target)


def test_publishing_only_resolves_to_published_failed_or_a_retry() -> None:
    assert lifecycle.ALLOWED[ItemStatus.PUBLISHING] == {
        ItemStatus.PUBLISHED,
        ItemStatus.FAILED,
        ItemStatus.SCHEDULED,
    }
    item = _item("publishing")
    lifecycle.return_to_scheduled(item)
    assert item.status == "scheduled"


@pytest.mark.parametrize(
    "status", ["draft", "needs_reapproval", "approved", "scheduled", "paused", "failed"]
)
def test_every_pending_status_can_be_edited_voided_or_cancelled(status: str) -> None:
    assert lifecycle.is_pending(_item(status))
    edited = _item(status)
    lifecycle.return_to_draft(edited)
    assert edited.status == "draft"
    voided = _item(status)
    lifecycle.mark_needs_reapproval(voided)
    assert voided.status == "needs_reapproval"
    cancelled = _item(status)
    lifecycle.cancel(cancelled)
    assert cancelled.status == "cancelled"


@pytest.mark.parametrize("status", ["publishing", "published", "cancelled"])
def test_non_pending_statuses_cannot_be_edited_voided_or_cancelled(status: str) -> None:
    assert not lifecycle.is_pending(_item(status))
    for change in (lifecycle.return_to_draft, lifecycle.mark_needs_reapproval, lifecycle.cancel):
        with pytest.raises(InvalidTransition):
            change(_item(status))


@pytest.mark.parametrize("status", ["approved", "scheduled"])
def test_pause_remembers_where_it_was_and_resume_returns_there(status: str) -> None:
    item = _item(status)
    lifecycle.pause(item)
    assert (item.status, item.paused_from) == ("paused", status)
    assert lifecycle.resume(item) == ItemStatus(status)
    assert (item.status, item.paused_from) == (status, None)


@pytest.mark.parametrize("status", ["draft", "needs_reapproval", "failed", "published"])
def test_only_approved_or_scheduled_items_can_be_paused(status: str) -> None:
    with pytest.raises(InvalidTransition):
        lifecycle.pause(_item(status))
    with pytest.raises(InvalidTransition):
        lifecycle.resume(_item(status))


def test_leaving_paused_any_other_way_forgets_the_paused_from_status() -> None:
    item = _item("scheduled")
    lifecycle.pause(item)
    lifecycle.mark_needs_reapproval(item)
    assert item.paused_from is None


def test_failure_carries_a_code_that_is_cleared_when_the_item_moves_on() -> None:
    item = _item("publishing")
    lifecycle.mark_failed(item, FailureCode.CHANNEL_ERROR, "boom")
    assert (item.status, item.failure_code, item.failure_detail) == (
        "failed",
        "channel_error",
        "boom",
    )
    lifecycle.return_to_draft(item)
    assert (item.failure_code, item.failure_detail) == (None, None)


def test_the_poster_asset_row_never_changes_status() -> None:
    poster = _item("draft", kind="poster")
    assert not lifecycle.is_publishable(poster)
    assert not lifecycle.is_pending(poster)
    for target in ItemStatus:
        assert not lifecycle.can_transition(poster, target)


def test_every_status_has_a_transition_entry() -> None:
    assert set(lifecycle.ALLOWED) == set(ItemStatus)
