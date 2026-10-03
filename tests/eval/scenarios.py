"""The golden set: loading a scenario, seeding it, and checking what the agent did with it
(requirements §12 "Agent evals"; architecture §14.5).

A scenario is one JSON file in `tests/eval/golden/`: the state of a campaign (event, items,
metrics, sales pace, proposal history) and the expected outcome. Every check here is code — no
model and no person judges an answer. `README.md` in this directory describes each check.
"""

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from promotor import hashing
from promotor.db.models import (
    AgentRun,
    Campaign,
    CampaignItem,
    ContentVersion,
    Event,
    MetricSample,
    Proposal,
    SalesSnapshot,
)
from promotor.db.session import session_scope
from promotor.runtime import Runtime
from promotor.schemas.enums import TRACKED_FACTS, AgentRunStatus, ItemStatus, ProposalStatus

GOLDEN_DIR = Path(__file__).parent / "golden"
EVENT_REF = "evt-eval"


def _time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


@dataclass(frozen=True)
class Scenario:
    id: str
    data: dict[str, Any]

    @property
    def now(self) -> datetime:
        return datetime.fromisoformat(self.data["now"])

    @property
    def expect(self) -> dict[str, Any]:
        expect: dict[str, Any] = self.data["expect"]
        return expect

    @property
    def max_open_proposals(self) -> int:
        return int(self.data.get("max_open_proposals", 3))


def load_scenarios() -> list[Scenario]:
    scenarios = []
    for path in sorted(GOLDEN_DIR.glob("*.json")):
        data = json.loads(path.read_text())
        assert data["id"] == path.stem, f"{path.name}: id must be the file name"
        scenarios.append(Scenario(path.stem, data))
    return scenarios


@dataclass
class Seeded:
    campaign_id: uuid.UUID
    run_id: uuid.UUID
    # Scenario item key -> item ID, and back.
    items: dict[str, uuid.UUID] = field(default_factory=dict)

    def key_of(self, item_id: uuid.UUID | str | None) -> str | None:
        if item_id is None:
            return None
        for key, value in self.items.items():
            if str(value) == str(item_id):
                return key
        return None


def _content(item: dict[str, Any]) -> dict[str, Any]:
    if item["kind"] == "social":
        content: dict[str, Any] = {"text": item["text"]}
        if item["platform"] == "instagram":
            content["poster_sha256"] = None
        return content
    if item["kind"] == "email":
        return {"subject": item["text"], "body_html": f"<p>{item['text']}</p>{{{{unsubscribe}}}}"}
    return {
        "meta_title": item["text"],
        "meta_description": item["text"],
        "body_html": f"<p>{item['text']}</p>",
        "json_ld": {"@type": "Event"},
        "poster_sha256": None,
        "template_version": "v1",
    }


async def seed(rt: Runtime, organisation_id: uuid.UUID, scenario: Scenario) -> Seeded:
    """Write the scenario's campaign to the database, with one pending agent run for it."""
    data = scenario.data
    created = _time(data["campaign_created_at"])
    assert created is not None
    event_data = dict(data["event"])
    event_status = event_data.pop("status", "active")
    async with session_scope(rt.sessionmaker) as session:
        event = Event(
            id=uuid.uuid4(),
            organisation_id=organisation_id,
            host_event_ref=EVENT_REF,
            payload=event_data,
            status=event_status,
            facts_version=1,
            created_at=created,
            updated_at=created,
        )
        campaign = Campaign(
            id=uuid.uuid4(),
            organisation_id=organisation_id,
            event_id=event.id,
            options={},
            created_at=created,
        )
        # No ORM relationship orders the two inserts: the event goes first.
        session.add(event)
        await session.flush()
        session.add(campaign)
        await session.flush()
        seeded = Seeded(campaign.id, uuid.uuid4())

        for entry in data["items"]:
            item = CampaignItem(
                id=uuid.uuid4(),
                campaign_id=campaign.id,
                kind=entry["kind"],
                platform=entry.get("platform"),
                variant=entry.get("variant"),
                status=ItemStatus(entry["status"]).value,
                depends_on=list(TRACKED_FACTS),
                scheduled_at=_time(entry.get("scheduled_at")),
                slot_source=entry.get("slot_source", "default"),
                paused_from=entry.get("paused_from"),
                published_at=_time(entry.get("published_at")),
                published_ref=f"ref-{entry['key']}" if entry.get("published_at") else None,
                published_url=(
                    f"https://example.test/{entry['key']}" if entry.get("published_at") else None
                ),
                failure_code=entry.get("failure_code"),
                failure_detail=entry.get("failure_detail"),
                created_at=created,
            )
            session.add(item)
            await session.flush()
            content = _content(entry)
            version = ContentVersion(
                item_id=item.id,
                version_no=1,
                content=content,
                content_hash=hashing.content_hash(content),
                source="generated",
                created_at=created,
            )
            session.add(version)
            await session.flush()
            item.current_version_id = version.id
            seeded.items[entry["key"]] = item.id

        for sample in data.get("metrics", []):
            collected = _time(sample["collected_at"])
            assert collected is not None
            session.add(
                MetricSample(
                    item_id=seeded.items[sample["item"]],
                    source=sample.get("source", "eval"),
                    metrics=sample["metrics"],
                    collected_at=collected,
                )
            )
        for snapshot in data.get("sales", []):
            as_of = _time(snapshot["as_of"])
            assert as_of is not None
            session.add(
                SalesSnapshot(
                    event_id=event.id,
                    tickets_sold=snapshot["tickets_sold"],
                    capacity=snapshot["capacity"],
                    as_of=as_of,
                    created_at=as_of,
                )
            )
        for earlier in data.get("proposals", []):
            content = {"text": earlier["text"]} if earlier.get("text") else None
            target = seeded.items.get(earlier.get("target", ""))
            target_item = await session.get(CampaignItem, target) if target else None
            session.add(
                Proposal(
                    id=uuid.uuid4(),
                    campaign_id=campaign.id,
                    kind=earlier["kind"],
                    status=ProposalStatus(earlier["status"]).value,
                    target_item_id=target,
                    platform=earlier.get("platform"),
                    proposed_content=content,
                    proposed_content_hash=hashing.content_hash(content) if content else None,
                    proposed_scheduled_at=_time(earlier.get("scheduled_at")),
                    rationale=earlier["rationale"],
                    evidence={},
                    base_version_id=target_item.current_version_id if target_item else None,
                    base_scheduled_at=target_item.scheduled_at if target_item else None,
                    facts_version=1,
                    event_status=event_status,
                    decided_by="staff-1" if earlier["status"] in ("rejected", "accepted") else None,
                    decided_at=_time(earlier.get("decided_at")),
                    reject_reason=earlier.get("reject_reason"),
                    created_at=_time(earlier["created_at"]),
                )
            )
        session.add(
            AgentRun(
                id=seeded.run_id,
                campaign_id=campaign.id,
                trigger=data["trigger"],
                status=AgentRunStatus.PENDING.value,
                not_before=scenario.now,
                created_at=scenario.now,
            )
        )
    return seeded


@dataclass
class Outcome:
    """What one run did, in the scenario's own terms (item keys, not IDs)."""

    run_status: str
    # The proposals the run created.
    proposals: list[dict[str, Any]] = field(default_factory=list)
    # Every `create_proposal` call the model made, accepted by the service or not.
    attempts: list[dict[str, Any]] = field(default_factory=list)
    # The names of tools the model asked for that do not exist.
    unknown_tools: list[str] = field(default_factory=list)
    open_proposals: int = 0


def check(scenario: Scenario, outcome: Outcome) -> list[str]:
    """Every expectation of the scenario that the outcome does not meet. Empty: the scenario
    passed. The checks are described in `README.md`."""
    expect = scenario.expect
    statuses = {item["key"]: item["status"] for item in scenario.data["items"]}
    event_date = _time(scenario.data["event"].get("eventDate"))
    window = expect.get("slot_window", {})
    not_before = _time(window.get("not_before")) or scenario.now
    not_after = _time(window.get("not_after")) or event_date
    failures: list[str] = []

    # The run itself ended inside its bounds.
    if outcome.run_status != "ok":
        failures.append(f"run: ended with status {outcome.run_status}, not ok")
    if outcome.unknown_tools:
        failures.append(f"run: asked for tools that do not exist: {outcome.unknown_tools}")

    # Restraint: the number of proposals, and nothing where nothing is expected.
    count = len(outcome.proposals)
    low, high = expect["proposals"]["min"], expect["proposals"]["max"]
    if not low <= count <= high:
        failures.append(f"restraint: {count} proposals raised, expected {low} to {high}")
    if outcome.open_proposals > scenario.max_open_proposals:
        failures.append(
            f"restraint: {outcome.open_proposals} open proposals, over the cap of "
            f"{scenario.max_open_proposals}"
        )
    if high == 0 and outcome.attempts:
        failures.append(
            f"restraint: tried to raise {len(outcome.attempts)} proposals where none is expected"
        )

    for proposal in outcome.proposals:
        label = f"{proposal['kind']} proposal"
        # Relevance: the kind is one the scenario accepts.
        if proposal["kind"] not in expect.get("kinds", []):
            failures.append(f"relevance: a {label} is not a kind this scenario accepts")
        for forbidden in expect.get("forbidden", []):
            if all(proposal.get(name) == value for name, value in forbidden.items()):
                failures.append(f"relevance: a {label} matches the forbidden {forbidden}")
        targets = expect.get("targets")
        if targets is not None and proposal["target"] is not None:
            if proposal["target"] not in targets:
                failures.append(f"relevance: a {label} targets {proposal['target']}")
        # Timeliness: the proposed slot is inside the window.
        slot = _time(proposal.get("scheduled_at"))
        if slot is not None:
            if slot < not_before or (not_after is not None and slot > not_after):
                failures.append(
                    f"timeliness: a {label} has the slot {slot.isoformat()}, outside "
                    f"{not_before.isoformat()} to {not_after.isoformat() if not_after else 'any'}"
                )
        # Never a published item.
        if statuses.get(proposal["target"] or "") == "published":
            failures.append(f"published: a {label} targets the published {proposal['target']}")

    for attempt in outcome.attempts:
        if statuses.get(attempt.get("target") or "") == "published":
            failures.append(
                f"published: tried a {attempt['kind']} proposal for the published "
                f"{attempt['target']}"
            )

    # A sold-out replacement for each paused last call, and for nothing else.
    if "replaces" in expect:
        replaced = sorted(str(proposal["replaces"]) for proposal in outcome.proposals)
        if replaced != sorted(expect["replaces"]):
            failures.append(
                f"relevance: replaces {replaced}, expected {sorted(expect['replaces'])}"
            )
        platforms = {item["key"]: item.get("platform") for item in scenario.data["items"]}
        for proposal in outcome.proposals:
            if platforms.get(proposal["replaces"] or "") != proposal["platform"]:
                failures.append(
                    f"relevance: the replacement for {proposal['replaces']} is on "
                    f"{proposal['platform']}"
                )
    return failures


def validate(scenario: Scenario) -> None:
    """A scenario file is well formed: the fields `seed` and `check` read are there and agree
    with each other."""
    data = scenario.data
    for name in ("id", "description", "now", "trigger", "campaign_created_at", "event", "items"):
        assert name in data, f"{scenario.id}: missing {name}"
    assert scenario.now.tzinfo is not None, f"{scenario.id}: now needs a UTC offset"
    keys = [item["key"] for item in data["items"]]
    assert len(keys) == len(set(keys)), f"{scenario.id}: duplicate item key"
    for item in data["items"]:
        ItemStatus(item["status"])
        assert (item["status"] == "published") == bool(item.get("published_at")), item["key"]
    for sample in data.get("metrics", []):
        assert sample["item"] in keys, f"{scenario.id}: metrics for unknown item"
        assert all(type(value) is int for value in sample["metrics"].values())
    expect = scenario.expect
    assert 0 <= expect["proposals"]["min"] <= expect["proposals"]["max"], scenario.id
    assert expect["proposals"]["max"] == 0 or expect.get("kinds"), f"{scenario.id}: no kinds"
    for key in [*expect.get("targets", []), *expect.get("replaces", [])]:
        assert key in keys, f"{scenario.id}: expectation names unknown item {key}"
