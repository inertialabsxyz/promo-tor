"""The agent's prompt says what the phase brief requires of it (architecture §14.3; FR-19)."""

import uuid
from datetime import UTC, datetime

import pytest

from promotor.agent import prompt
from promotor.agent.triggers import event_has_passed
from promotor.db.models import AgentRun
from promotor.metrics.service import milestones_crossed
from promotor.schemas.enums import AgentTrigger, ProposalKind

NOW = datetime(2026, 10, 2, 9, 0, tzinfo=UTC)


def test_the_system_prompt_states_the_role_and_its_limits() -> None:
    text = prompt.system_prompt()
    assert "campaign agent" in text
    # The agent only proposes (D9).
    assert "You cannot approve, publish, schedule, cancel or edit anything" in text
    assert "changes nothing until a member of staff accepts it" in text
    # Raising no proposal is a valid outcome (FR-16).
    assert "Raising no proposal is a correct result" in text
    # Every proposal kind is described.
    for kind in ProposalKind:
        assert f"- {kind.value} —" in text
    # Content comes from promo-kit, never from the agent.
    assert "You never write content" in text
    # The sold-out instruction (FR-19).
    assert "When the event sells out" in text
    assert "replaces_item_id" in text and "waiting list" in text


def test_the_system_prompt_carries_the_organisations_rejection_reasons() -> None:
    assert "reasons this centre's staff gave" not in prompt.system_prompt()
    text = prompt.system_prompt(
        [
            {"kind": "new_post", "platform": "instagram", "reason": "Three posts are enough."},
            {"kind": "pause", "platform": None, "reason": "We never hold the last call."},
        ]
    )
    assert "- new_post on instagram: Three posts are enough." in text
    assert "- pause: We never hold the last call." in text
    assert text.startswith(prompt.system_prompt())


@pytest.mark.parametrize("trigger", list(AgentTrigger))
def test_the_run_prompt_names_the_campaign_the_time_and_the_trigger(trigger: AgentTrigger) -> None:
    run = AgentRun(id=uuid.uuid4(), campaign_id=uuid.uuid4(), trigger=trigger.value)
    text = prompt.run_prompt(run, NOW)
    assert str(run.campaign_id) in text
    assert "2026-10-02T09:00:00+00:00" in text
    assert f"({trigger.value})" in text
    others = [
        prompt.run_prompt(AgentRun(campaign_id=run.campaign_id, trigger=t.value), NOW)
        for t in AgentTrigger
        if t != trigger
    ]
    assert text not in others


def test_milestones_crossed() -> None:
    milestones = [0.5, 0.75, 0.9]
    assert milestones_crossed(milestones, 0.0, 0.49) == []
    assert milestones_crossed(milestones, 0.0, 0.5) == [0.5]
    assert milestones_crossed(milestones, 0.5, 0.6) == []
    assert milestones_crossed(milestones, 0.4, 0.95) == [0.5, 0.75, 0.9]
    assert milestones_crossed(milestones, 0.95, 1.0) == []
    assert milestones_crossed(milestones, 0.8, 0.6) == []


def test_event_has_passed() -> None:
    assert event_has_passed({"eventDate": "2026-10-01T19:30:00+01:00"}, NOW)
    assert not event_has_passed({"eventDate": "2026-12-01T19:30:00+01:00"}, NOW)
    assert not event_has_passed({}, NOW)
    assert not event_has_passed({"eventDate": None}, NOW)
