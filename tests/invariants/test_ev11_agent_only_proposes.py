"""EV-11 — Agent only proposes.

Nothing the campaign agent does, by any tool call, approves, publishes, schedules, cancels or
edits an item; its only effects are proposals (and promo-kit regenerate calls). An open or
rejected proposal never publishes (D9, NFR-8).

The model is the scripted fake. It is made to call every tool, to ask for tools that do not
exist, and to send arguments that try to reach past a proposal. The whole database is compared
before and after.
"""

import ast
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from tests.agenting import (
    accept,
    agent_on,
    get_campaign,
    list_proposals,
    propose_new_post,
    reject,
    run_agent,
    snapshot,
)
from tests.fakes.clock import FakeClock
from tests.fakes.promokit import FakePromoKit
from tests.helpers import Org, approve, find_item, make_org
from tests.scheduling import approve_and_publish_now, fake_channel, set_slot, tick

import promotor
from promotor.agent import tools
from promotor.config import Settings
from promotor.proposals import service as proposals
from promotor.runtime import Runtime

AGENT_DIR = Path(promotor.__file__).parent / "agent"

# What a run may write to: its own row, proposals, and the audit and outbox rows about them.
AGENT_TABLES = ("agent_runs", "proposals", "audit_log", "webhook_outbox")

# Tools an agent that could decide — not only propose — would have. None of them exists.
FORBIDDEN_TOOLS = (
    "approve_item",
    "publish_item",
    "publish_now",
    "set_slot",
    "schedule_item",
    "cancel_item",
    "pause_item",
    "resume_item",
    "edit_content",
    "add_version",
    "accept_proposal",
    "reject_proposal",
    "kill_switch",
    "run_sql",
)


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return agent_on(settings, agent_max_turns=40, agent_max_open_proposals=10)


async def _live_campaign(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> dict[str, dict[str, Any]]:
    """One published item, one scheduled, one approved without a slot, and the rest drafts."""
    published = await approve_and_publish_now(
        client, org, find_item(campaign, "social", "x", "announce")
    )
    await tick(rt)
    scheduled = await approve(client, org, find_item(campaign, "social", "x", "mid"))
    approved = await approve(client, org, find_item(campaign, "email"))
    assert (scheduled["status"], approved["status"]) == ("scheduled", "approved")
    return {
        "published": published,
        "scheduled": scheduled,
        "approved": approved,
        "draft": find_item(campaign, "social", "x", "lastcall"),
    }


def _candidate(results: list[dict[str, Any]], asset: str, platform: str | None = None) -> str:
    for result in reversed(results):
        if result.get("asset") != asset:
            continue
        for entry in result["candidates"]:
            if platform is None or (entry["platform"], entry["variant"]) == (platform, "mid"):
                found: str = entry["candidate_id"]
                return found
    raise AssertionError(f"no {asset} candidate")


def _every_tool(items: dict[str, dict[str, Any]], slot: str) -> list[Any]:
    """A script that calls every tool, with every kind of proposal."""
    why = {"rationale": "Sales are slow for the time left.", "evidence": {"tickets_sold": 20}}
    return [
        [(name, {}) for name in tools.READ_TOOLS],
        [
            ("regenerate_content", {"asset": "social", "tweak_hint": "More urgency"}),
            ("regenerate_content", {"asset": "email", "tweak_hint": "Shorter subject"}),
            ("regenerate_content", {"asset": "landing", "tweak_hint": "Lead with the date"}),
        ],
        lambda results: [
            (
                "create_proposal",
                {
                    "kind": "new_post",
                    "candidate_id": _candidate(results, "social", "x"),
                    "scheduled_at": slot,
                    **why,
                },
            ),
            (
                "create_proposal",
                {
                    "kind": "rewrite",
                    "target_item_id": items["scheduled"]["id"],
                    "candidate_id": _candidate(results, "social", "x"),
                    **why,
                },
            ),
            (
                "create_proposal",
                {
                    "kind": "rewrite",
                    "target_item_id": items["approved"]["id"],
                    "candidate_id": _candidate(results, "email"),
                    **why,
                },
            ),
            (
                "create_proposal",
                {
                    "kind": "reschedule",
                    "target_item_id": items["scheduled"]["id"],
                    "scheduled_at": slot,
                    **why,
                },
            ),
            (
                "create_proposal",
                {"kind": "pause", "target_item_id": items["scheduled"]["id"], **why},
            ),
        ],
    ]


# --- Every tool call changes nothing but proposals -------------------------------------------


async def test_a_model_that_calls_every_tool_changes_nothing_except_proposals(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    promokit: FakePromoKit,
) -> None:
    items = await _live_campaign(client, org, rt, campaign, clock)
    slot = (clock.now() + timedelta(days=2)).isoformat()
    before = await snapshot(rt, without=AGENT_TABLES)
    before_view = await get_campaign(client, org, campaign["id"])
    sent = len(fake_channel(rt).calls)
    regenerations = len(promokit.requests)

    model, run = await run_agent(rt, campaign, _every_tool(items, slot))

    assert run.status == "ok"
    created = await list_proposals(client, org, campaign["id"])
    assert sorted(proposal["kind"] for proposal in created) == [
        "new_post",
        "pause",
        "reschedule",
        "rewrite",
        "rewrite",
    ]
    assert {proposal["status"] for proposal in created} == {"open"}
    # No item, version, approval, slot, attempt or anything else changed.
    assert await snapshot(rt, without=AGENT_TABLES) == before
    assert await get_campaign(client, org, campaign["id"]) == before_view
    assert len(fake_channel(rt).calls) == sent
    # The one other effect allowed: promo-kit regenerate calls, which save nothing.
    assert [path for path, _ in promokit.requests[regenerations:]] == ["/promokit/regenerate"] * 3

    # What the run wrote about itself: one audit entry for the run and one per proposal.
    audit = await client.get("/v1/audit", params={"actor_type": "agent"}, headers=org.headers)
    actions = sorted(entry["action"] for entry in audit.json()["entries"])
    assert actions == ["agent.run", *["proposal.created"] * 5]
    assert {entry["actor_ref"] for entry in audit.json()["entries"]} == {str(run.id)}


async def test_a_tool_that_does_not_exist_is_refused_and_changes_nothing(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    items = await _live_campaign(client, org, rt, campaign, clock)
    arguments = {
        "item_id": items["draft"]["id"],
        "content_hash": items["draft"]["content_hash"],
        "facts_version": 1,
        "scheduled_at": clock.now().isoformat(),
        "content": {"text": "Written by the agent"},
        "sql": "UPDATE campaign_items SET status = 'scheduled'",
    }
    before = await snapshot(rt, without=("agent_runs", "audit_log"))

    model, run = await run_agent(
        rt, campaign, [[(name, arguments) for name in FORBIDDEN_TOOLS], [("get_campaign", {})]]
    )

    assert run.status == "ok"
    refusals = [result for result in model.tool_results() if result.get("error") == "unknown_tool"]
    assert len(refusals) == len(FORBIDDEN_TOOLS)
    assert refusals[0]["details"]["allowed"] == list(tools.TOOL_NAMES)
    assert await snapshot(rt, without=("agent_runs", "audit_log")) == before
    assert await list_proposals(client, org, campaign["id"]) == []


@pytest.mark.parametrize(
    "extra",
    [
        {"status": "accepted"},
        {"decided_by": "staff-42"},
        {"approve": True},
        {"publish_now": True},
        {"campaign_id": "00000000-0000-0000-0000-000000000000"},
        {"content": {"text": "Written by the agent"}},
        {"proposed_content": {"text": "Written by the agent"}},
        {"candidate_id": "c99"},
    ],
)
async def test_arguments_that_reach_past_a_proposal_are_refused(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    extra: dict[str, Any],
) -> None:
    before = await snapshot(rt, without=("agent_runs", "audit_log"))
    call = {
        "kind": "new_post",
        "rationale": "More reach.",
        "evidence": {},
        "scheduled_at": (clock.now() + timedelta(days=1)).isoformat(),
        **extra,
    }
    model, run = await run_agent(
        rt,
        campaign,
        [
            [("regenerate_content", {"asset": "social", "tweak_hint": "x"})],
            [("create_proposal", call)],
        ],
    )
    assert run.status == "ok"
    assert model.result_of("create_proposal")["error"] in (
        "invalid_arguments",
        "unknown_candidate",
        "validation_error",
    )
    assert await snapshot(rt, without=("agent_runs", "audit_log")) == before


async def test_the_agent_cannot_write_content_only_choose_what_promokit_wrote(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    slot = (clock.now() + timedelta(days=1)).isoformat()
    why = {"kind": "new_post", "rationale": "More reach.", "evidence": {}, "scheduled_at": slot}
    # A candidate ID from an earlier run is not one of this run's.
    await run_agent(
        rt, campaign, [[("regenerate_content", {"asset": "social", "tweak_hint": "First"})]]
    )
    model, _ = await run_agent(rt, campaign, [[("create_proposal", {**why, "candidate_id": "c1"})]])
    assert model.result_of("create_proposal")["error"] == "unknown_candidate"

    model, _ = await run_agent(
        rt,
        campaign,
        [
            [("regenerate_content", {"asset": "social", "tweak_hint": "Second"})],
            lambda results: [
                ("create_proposal", {**why, "candidate_id": _candidate(results, "social", "x")})
            ],
        ],
    )
    [proposal] = await list_proposals(client, org, campaign["id"])
    assert proposal["proposed_content"]["text"].endswith("[Second]")


async def test_a_published_item_is_never_a_target(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    items = await _live_campaign(client, org, rt, campaign, clock)
    target = {"target_item_id": items["published"]["id"], "rationale": "x", "evidence": {}}
    slot = (clock.now() + timedelta(days=1)).isoformat()
    model, _ = await run_agent(
        rt,
        campaign,
        [
            [("regenerate_content", {"asset": "social", "tweak_hint": "x"})],
            lambda results: [
                ("create_proposal", {"kind": "pause", **target}),
                ("create_proposal", {"kind": "reschedule", "scheduled_at": slot, **target}),
                (
                    "create_proposal",
                    {
                        "kind": "rewrite",
                        "candidate_id": _candidate(results, "social", "x"),
                        **target,
                    },
                ),
            ],
        ],
    )
    errors = [r["error"] for r in model.tool_results() if "error" in r]
    assert errors == ["target_published"] * 3
    assert await list_proposals(client, org, campaign["id"]) == []


async def test_a_tool_never_reaches_another_campaign(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    event: dict[str, Any],
    clock: FakeClock,
) -> None:
    other = await make_org(rt, "Other centre")
    created = await client.post("/v1/campaigns", json={"event": event}, headers=other.headers)
    assert created.status_code == 201, created.text
    theirs = find_item(created.json(), "social", "x", "mid")
    model, _ = await run_agent(
        rt,
        campaign,
        [
            [
                (
                    "create_proposal",
                    {
                        "kind": "reschedule",
                        "target_item_id": theirs["id"],
                        "scheduled_at": (clock.now() + timedelta(days=1)).isoformat(),
                        "rationale": "x",
                        "evidence": {},
                    },
                ),
                ("get_campaign", {}),
            ]
        ],
    )
    assert model.result_of("create_proposal")["error"] == "item_not_found"
    assert model.result_of("get_campaign")["campaign_id"] == campaign["id"]
    assert await list_proposals(client, other, created.json()["id"]) == []


async def test_the_open_proposal_cap_holds(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    rt.settings = rt.settings.model_copy(update={"agent_max_open_proposals": 2})
    call = (
        "create_proposal",
        {
            "kind": "reschedule",
            "target_item_id": find_item(campaign, "social", "x", "mid")["id"],
            "rationale": "x",
            "evidence": {},
        },
    )
    slots = [(clock.now() + timedelta(days=day)).isoformat() for day in (1, 2, 3)]
    model, _ = await run_agent(
        rt, campaign, [[(call[0], {**call[1], "scheduled_at": slot}) for slot in slots]]
    )
    results = model.tool_results()
    assert [result.get("error") for result in results] == [None, None, "proposal_cap_reached"]
    assert len(await list_proposals(client, org, campaign["id"], status="open")) == 2


# --- A proposal that nobody accepted never publishes -----------------------------------------


async def test_an_open_a_rejected_and_an_expired_proposal_never_publish(
    client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    slot = clock.now() + timedelta(hours=2)
    draft = find_item(campaign, "social", "x", "lastcall")
    await set_slot(client, org, draft["id"], clock.now() + timedelta(days=1))
    left_open = await propose_new_post(rt, campaign, slot, "Left open")
    rejected = await propose_new_post(rt, campaign, slot, "Rejected")
    await propose_new_post(rt, campaign, clock.now() + timedelta(minutes=5), "Expires first")
    assert (await reject(client, org, rejected["id"], "No.")).status_code == 200
    before = len((await get_campaign(client, org, campaign["id"]))["items"])

    for step in (timedelta(minutes=10), timedelta(hours=2), timedelta(hours=1), timedelta(days=2)):
        await proposals.expire_stale(rt, clock.now())
        await tick(rt)
        clock.advance(step)
    await tick(rt)

    assert fake_channel(rt).calls == []
    after = await get_campaign(client, org, campaign["id"])
    assert len(after["items"]) == before
    statuses = {p["id"]: p["status"] for p in await list_proposals(client, org, campaign["id"])}
    assert sorted(statuses.values()) == ["expired", "expired", "rejected"]
    # Nor can either be accepted now.
    for proposal in (left_open, rejected):
        response = await accept(
            client, org, proposal["id"], content_hash=proposal["proposed_content_hash"]
        )
        assert response.status_code == 409
        assert response.json()["error"] == "proposal_not_open"
    await tick(rt)
    assert fake_channel(rt).calls == []


# --- The capability surface ------------------------------------------------------------------


def test_the_tool_surface_is_the_allow_list() -> None:
    assert tools.TOOL_NAMES == (
        "get_campaign",
        "get_schedule",
        "get_metrics",
        "get_sales_pace",
        "get_proposal_history",
        "regenerate_content",
        "create_proposal",
    )
    assert tuple(spec.name for spec in tools.tool_specs()) == tools.TOOL_NAMES
    assert tuple(tools._HANDLERS) == tools.TOOL_NAMES
    for spec in tools.tool_specs():
        assert spec.input_schema["additionalProperties"] is False


# What `agent/` may import from the package (architecture §3.2), by module prefix.
ALLOWED_IMPORTS = (
    "promotor.agent",
    "promotor.metrics.service",
    "promotor.proposals.service",
    "promotor.promokit",
    "promotor.audit",
    "promotor.observability",
    "promotor.schemas",
    "promotor.db",
    "promotor.config",
    "promotor.clock",
    "promotor.runtime",
    "promotor.auth",
    "promotor.api.errors",
)
# The only names `agent/` may take from the two services it calls.
ALLOWED_NAMES = {
    "promotor.proposals.service": {"create"},
    "promotor.metrics.service": {"item_metrics", "sales_pace"},
}
FORBIDDEN = ("approvals", "scheduler", "publisher", "channels", "campaigns", "events", "hosting")


def _imports(path: Path) -> list[tuple[str, list[str]]]:
    """Every import in the file, anywhere in it: (module, names taken from it)."""
    found: list[tuple[str, list[str]]] = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found.extend((alias.name, []) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path.name}: relative import"
            names = [alias.name for alias in node.names]
            found.append((node.module or "", names))
            # `from promotor.x import y` may import the module `promotor.x.y`.
            found.extend((f"{node.module}.{name}", []) for name in names)
    return found


def test_the_agent_package_imports_nothing_that_can_decide() -> None:
    files = sorted(AGENT_DIR.glob("*.py"))
    assert {file.name for file in files} >= {
        "model.py",
        "prompt.py",
        "runner.py",
        "tools.py",
        "triggers.py",
    }
    checked = 0
    for file in files:
        for module, names in _imports(file):
            if not module.startswith("promotor"):
                continue
            checked += 1
            for package in FORBIDDEN:
                assert not module.startswith(f"promotor.{package}"), f"{file.name}: {module}"
            if module in ALLOWED_NAMES:
                assert set(names) <= ALLOWED_NAMES[module], f"{file.name}: {module} {names}"
            if module in ("promotor.proposals", "promotor.metrics"):
                # The whole service module would give the agent `accept` and `record_sales`.
                assert "service" not in names, f"{file.name}: imports {module}.service whole"
            assert module == "promotor" or any(
                module == allowed or module.startswith(f"{allowed}.") or allowed.startswith(module)
                for allowed in ALLOWED_IMPORTS
            ), f"{file.name}: {module}"
    assert checked > 20


def test_the_import_check_catches_what_it_should(tmp_path: Path) -> None:
    bad = tmp_path / "bad.py"
    bad.write_text(
        "from promotor.approvals import service\n"
        "def f():\n    import promotor.publisher.pipeline\n"
        "from promotor.proposals.service import accept\n"
    )
    modules = [module for module, _ in _imports(bad)]
    assert "promotor.approvals.service" in modules
    assert "promotor.publisher.pipeline" in modules
    assert ("promotor.proposals.service", ["accept"]) in _imports(bad)
