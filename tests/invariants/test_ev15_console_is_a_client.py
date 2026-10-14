"""EV-15 — The console is only a client.

The console imports no database or service module, and each action it does is a call to the
public API — the host stand-in forms included, which go through the signed webhooks
(requirements D11, FR-20, FR-22, NFR-9; architecture §3.2, §20.1, §20.6).

This module checks the import rule in both directions, and each method of `ApiClient` against
the tables of architecture §20.3 and §20.4. The page modules have their own modules for the
actions of their pages: `test_ev15_console_campaigns.py` and `test_ev15_console_channels.py`.
"""

import ast
import inspect
import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from tests.agenting import agent_on, propose_new_post
from tests.console.conftest import *  # noqa: F403  (the console fixtures)
from tests.console.conftest import TESTER, ApiCalls, BuildConsole, console_routes
from tests.emailing import API_KEY as RESEND_KEY
from tests.emailing import FROM_ADDRESS, resend_transport
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.promokit import FakePromoKit
from tests.fakes.resend import FakeResend
from tests.helpers import Org, find_item
from tests.xposting import x_settings

import promotor
from promotor import auth, signing
from promotor.api.app import create_app as create_api_app
from promotor.config import Settings
from promotor.console.client import ApiClient, ApiError, Blob
from promotor.console.settings import ConsoleSettings
from promotor.runtime import Runtime
from promotor.schemas import (
    ApproveRequest,
    CampaignCreateRequest,
    EditContentRequest,
    EmailConnectionRequest,
    EventChangeRequest,
    EventIn,
    OAuthStartRequest,
    ProposalAcceptRequest,
    ProposalRejectRequest,
    RegenerateRequest,
    SalesSnapshotRequest,
    ScheduleRequest,
)
from promotor.schemas.enums import (
    AssetName,
    ConnectionChannel,
    EventChangeType,
    OAuthChannel,
)

SRC = Path(promotor.__file__).parent
CONSOLE = SRC / "console"

# --- The import rule (architecture §3.2) ------------------------------------------------------

# What `console/` may import from the package, by module prefix.
ALLOWED_IMPORTS = ("promotor.console", "promotor.signing", "promotor.schemas")
# What the console process must never load: the database, the settings and the services.
FORBIDDEN_AT_RUN_TIME = (
    "sqlalchemy", "psycopg", "alembic", "boto3", "anthropic", "structlog", "promotor.db",
    "promotor.config", "promotor.runtime", "promotor.auth", "promotor.observability",
    "promotor.clock", "promotor.api", "promotor.campaigns", "promotor.approvals",
    "promotor.scheduler", "promotor.publisher", "promotor.channels", "promotor.events",
    "promotor.proposals", "promotor.agent", "promotor.metrics", "promotor.connections",
    "promotor.hosting", "promotor.webhooks", "promotor.promokit", "promotor.audit",
)  # fmt: skip


def _imports(path: Path) -> list[str]:
    """Every module that the file imports, anywhere in it."""
    found: list[str] = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path.name}: relative import"
            found.append(node.module or "")
            # `from promotor import x` imports the module `promotor.x`.
            found.extend(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def _allowed(module: str) -> bool:
    return any(module == prefix or module.startswith(prefix + ".") for prefix in ALLOWED_IMPORTS)


def test_the_console_imports_only_itself_signing_and_the_schemas() -> None:
    files = sorted(CONSOLE.rglob("*.py"))
    assert {file.relative_to(CONSOLE).as_posix() for file in files} >= {
        "app.py", "auth.py", "client.py", "logging.py", "settings.py", "urls.py",
        "pages/__init__.py", "pages/campaigns.py", "pages/connections.py",
        "pages/proposals.py", "pages/standin.py",
    }  # fmt: skip
    checked = 0
    for file in files:
        for module in _imports(file):
            if module == "promotor" or module.startswith("promotor."):
                checked += 1
                assert _allowed(module), f"{file.relative_to(SRC)} imports {module}"
    assert checked > 10


def test_no_other_package_imports_the_console() -> None:
    files = [file for file in sorted(SRC.rglob("*.py")) if CONSOLE not in file.parents]
    assert len(files) > 50
    for file in files:
        for module in _imports(file):
            assert not module.startswith("promotor.console"), f"{file.relative_to(SRC)}: {module}"


def test_what_the_console_imports_has_no_database_import() -> None:
    # `signing` and `schemas/` are the two doors of the console into the package.
    for file in [SRC / "signing.py", *sorted((SRC / "schemas").glob("*.py"))]:
        for module in _imports(file):
            if module.startswith("promotor"):
                assert module.startswith("promotor.schemas"), f"{file.name} imports {module}"
    for module in _imports(SRC / "signing.py"):
        assert module in {"hashlib", "hmac", "datetime", "datetime.datetime"}, module


def test_the_console_process_loads_no_database_settings_or_service_module() -> None:
    # In a new interpreter: this process has already loaded the whole package.
    code = (
        "import sys, promotor.console.app; "
        "print('\\n'.join(sorted(m for m in sys.modules if m.split('.')[0] in "
        "('promotor', 'sqlalchemy', 'psycopg', 'alembic', 'boto3', 'anthropic', 'structlog'))))"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    loaded = done.stdout.split()
    assert "promotor.console.app" in loaded and "promotor.console.pages.standin" in loaded
    for module in loaded:
        for forbidden in FORBIDDEN_AT_RUN_TIME:
            assert module != forbidden and not module.startswith(forbidden + "."), module
    assert {module for module in loaded if not module.startswith("promotor.console")} <= (
        {"promotor", "promotor.signing"}
        | {module for module in loaded if module.startswith("promotor.schemas")}
    )


def test_only_the_api_client_calls_the_api() -> None:
    for file in sorted(CONSOLE.rglob("*.py")):
        name = file.relative_to(CONSOLE).as_posix()
        # `app.py` names the type of the transport that it gives to `ApiClient`.
        if name in ("client.py", "app.py"):
            continue
        for module in _imports(file):
            assert module.split(".")[0] not in ("httpx", "httpcore", "requests", "urllib3"), name
    source = (CONSOLE / "app.py").read_text()
    assert "httpx.AsyncClient" not in source and ".request(" not in source


def _api_calls_of_the_contract(rt: Runtime) -> set[tuple[str, str]]:
    """(method, path) of every call in the api's OpenAPI document."""
    paths: dict[str, dict[str, Any]] = create_api_app(rt).openapi()["paths"]
    return {(method.upper(), path) for path, methods in paths.items() for method in methods}


def test_the_two_apps_share_no_route(console_app: FastAPI, rt: Runtime) -> None:
    console_paths = {route.path for route in console_routes(console_app)}
    api_paths = {path for _, path in _api_calls_of_the_contract(rt)}
    assert len(api_paths) > 20
    # Each process has its own health check at the root.
    assert console_paths & api_paths == {"/healthz"}
    assert not any(path.startswith("/v1") for path in console_paths)


# --- Each `ApiClient` method is one call of the tables (architecture §20.3, §20.4) ------------

# Method of `ApiClient` → the call of architecture §7 that it makes.
CALLS = {
    "list_campaigns": ("GET", "/v1/campaigns"),
    "create_campaign": ("POST", "/v1/campaigns"),
    "get_campaign": ("GET", "/v1/campaigns/{campaign_id}"),
    "get_blob": ("GET", "/v1/blobs/{sha256}"),
    "edit_content": ("PUT", "/v1/items/{item_id}/content"),
    "regenerate": ("POST", "/v1/campaigns/{campaign_id}/assets/{asset}/regenerate"),
    "approve": ("POST", "/v1/items/{item_id}/approve"),
    "set_schedule": ("PUT", "/v1/items/{item_id}/schedule"),
    "pause_item": ("POST", "/v1/items/{item_id}/pause"),
    "resume_item": ("POST", "/v1/items/{item_id}/resume"),
    "cancel_item": ("POST", "/v1/items/{item_id}/cancel"),
    "cancel_pending_for_event": ("POST", "/v1/events/{host_event_ref}/cancel-pending"),
    "list_connections": ("GET", "/v1/connections"),
    "connect_email": ("PUT", "/v1/connections/email"),
    "oauth_start": ("POST", "/v1/connections/{channel}/oauth/start"),
    "disconnect": ("DELETE", "/v1/connections/{channel}"),
    "list_proposals": ("GET", "/v1/campaigns/{campaign_id}/proposals"),
    "accept_proposal": ("POST", "/v1/proposals/{proposal_id}/accept"),
    "reject_proposal": ("POST", "/v1/proposals/{proposal_id}/reject"),
    "send_event_change": ("POST", "/v1/events/{host_event_ref}/changes"),
    "send_sales": ("POST", "/v1/events/{host_event_ref}/sales"),
}
# The two host stand-in calls carry the webhook signature (§20.4).
SIGNED = {"send_event_change", "send_sales"}
NOT_A_CALL = {"for_tester", "aclose"}

REF = "evt-console-1"
EVENT = EventIn(
    host_event_ref=REF,
    title="Console Jazz Night",
    description="An evening of jazz in the courtyard.",
    eventDate="2026-12-01T19:30:00+01:00",  # type: ignore[arg-type]  # pydantic reads the text
    venue="The Courtyard",
    price="€12",
)


# The console's connections page, the return address after the consent (architecture §20.3).
RETURN_URL = "https://console.test/connections"


@pytest.fixture
def settings(settings: Settings) -> Settings:
    # The fake channel, the agent's proposals and the X OAuth configuration.
    return agent_on(x_settings(settings)).model_copy(
        update={"oauth_return_origins": ["https://console.test"]}
    )


@pytest.fixture
def resend() -> FakeResend:
    return FakeResend()


@pytest.fixture
def transport(promokit: FakePromoKit, host: FakeHost, resend: FakeResend) -> httpx.MockTransport:
    return resend_transport(promokit, host, resend)


def test_the_api_client_has_one_method_for_each_call_and_no_other(rt: Runtime) -> None:
    methods = {
        name
        for name, member in inspect.getmembers(ApiClient, inspect.isfunction)
        if not name.startswith("_")
    }
    assert methods - NOT_A_CALL == set(CALLS)
    for name in CALLS:
        assert inspect.iscoroutinefunction(getattr(ApiClient, name)), name
    # Each call is a path of the public API (§7); the console adds none.
    assert set(CALLS.values()) <= _api_calls_of_the_contract(rt)
    # FR-20 names the kill switch for an event only (§20.3).
    assert ("POST", "/v1/organisation/cancel-pending") not in CALLS.values()


def _json_time(moment: datetime) -> str:
    """A UTC time as pydantic writes it in JSON: with `Z`, which is an offset (ISO 8601)."""
    return moment.isoformat().replace("+00:00", "Z")


class Checker:
    """Checks the last request that reached the api against the table."""

    def __init__(self, calls: ApiCalls, org: Org, clock: FakeClock) -> None:
        self.calls, self.org, self.clock = calls, org, clock
        self.seen: set[str] = set()

    def check(self, name: str, **values: Any) -> httpx.Request:
        method, pattern = CALLS[name]
        request = self.calls.last
        assert (request.method, request.url.path) == (method, pattern.format(**values)), name
        assert request.headers["Authorization"] == f"Bearer {self.org.api_key}"
        # The tester's name is the actor of each call (§19 item 53).
        assert request.headers["X-Actor"] == TESTER, name
        signature = request.headers.get(signing.SIGNATURE_HEADER)
        if name in SIGNED:
            # Of the exact bytes of the body, with the organisation's secret, at the clock's time.
            assert auth.verify_signature(
                self.org.inbound_secret, request.content, signature, self.clock.now(), 0
            ), name
        else:
            assert signature is None, name
        self.seen.add(name)
        return request


async def test_each_api_client_method_sends_the_call_of_the_table(
    console_app: FastAPI,
    api_calls: ApiCalls,
    rt: Runtime,
    org: Org,
    clock: FakeClock,
) -> None:
    api: ApiClient = console_app.state.api.for_tester(TESTER)
    checker = Checker(api_calls, org, clock)

    # --- Campaigns ---
    request_body = CampaignCreateRequest(event=EVENT, email_list_id="aud_123")
    campaign = await api.create_campaign(request_body)
    sent = json.loads(checker.check("create_campaign").content)
    assert sent["event"]["host_event_ref"] == REF and sent["email_list_id"] == "aud_123"
    assert sent["event"]["eventDate"] == "2026-12-01T19:30:00+01:00"
    assert campaign.host_event_ref == REF and campaign.created_by == TESTER

    assert [c.id for c in (await api.list_campaigns()).campaigns] == [campaign.id]
    # No page has a filter, so the call has no query.
    assert not checker.check("list_campaigns").url.query

    assert (await api.get_campaign(campaign.id)).id == campaign.id
    checker.check("get_campaign", campaign_id=campaign.id)

    poster = next(item for item in campaign.items if item.kind == "poster")
    assert poster.content is not None
    blob = await api.get_blob(poster.content["sha256"])
    checker.check("get_blob", sha256=poster.content["sha256"])
    assert isinstance(blob, Blob) and blob.content_type == "image/png" and blob.data

    posts = [item for item in campaign.items if item.platform == "x"]
    first, second = posts[0], posts[1]
    edited = await api.edit_content(first.id, EditContentRequest(content={"text": "A new text"}))
    request = checker.check("edit_content", item_id=first.id)
    assert json.loads(request.content) == {"content": {"text": "A new text"}}
    assert edited.content == {"text": "A new text"} and edited.content_hash != first.content_hash

    regenerated = await api.regenerate(
        campaign.id, AssetName.EMAIL, RegenerateRequest(tweak_hint="Make it shorter")
    )
    request = checker.check("regenerate", campaign_id=campaign.id, asset="email")
    assert json.loads(request.content) == {"tweak_hint": "Make it shorter"}
    assert regenerated.id == campaign.id

    # The approve call carries exactly the two values that it is given.
    assert edited.content_hash is not None
    approved = await api.approve(
        first.id,
        ApproveRequest(content_hash=edited.content_hash, facts_version=edited.facts_version),
    )
    request = checker.check("approve", item_id=first.id)
    assert json.loads(request.content) == {
        "content_hash": edited.content_hash,
        "facts_version": edited.facts_version,
    }
    assert approved.approval is not None and approved.approval.approved_by == TESTER

    slot = clock.now() + timedelta(days=3)
    scheduled = await api.set_schedule(first.id, ScheduleRequest(scheduled_at=slot))
    request = checker.check("set_schedule", item_id=first.id)
    assert json.loads(request.content) == {"scheduled_at": _json_time(slot), "publish_now": False}
    assert scheduled.scheduled_at == slot

    assert (await api.pause_item(first.id)).status == "paused"
    checker.check("pause_item", item_id=first.id)
    assert (await api.resume_item(first.id)).status == "scheduled"
    checker.check("resume_item", item_id=first.id)
    assert (await api.cancel_item(second.id)).status == "cancelled"
    checker.check("cancel_item", item_id=second.id)

    # --- Connections ---
    assert (await api.list_connections()).connections == []
    checker.check("list_connections")
    connection = await api.connect_email(
        EmailConnectionRequest(api_key=SecretStr(RESEND_KEY), from_address=FROM_ADDRESS)
    )
    request = checker.check("connect_email")
    # The key itself reaches the api, not the mask of a `SecretStr`.
    assert json.loads(request.content) == {"api_key": RESEND_KEY, "from_address": FROM_ADDRESS}
    assert connection.channel == "email" and connection.status == "connected"
    started = await api.oauth_start(OAuthChannel.X, OAuthStartRequest(return_url=RETURN_URL))
    request = checker.check("oauth_start", channel="x")
    assert json.loads(request.content) == {"return_url": RETURN_URL}
    assert started.authorization_url.startswith("https://")
    assert await api.disconnect(ConnectionChannel.EMAIL) is None
    checker.check("disconnect", channel="email")

    # --- Proposals ---
    accepted_one = await propose_new_post(rt, campaign.model_dump(mode="json"), slot)
    rejected_one = await propose_new_post(rt, campaign.model_dump(mode="json"), slot, "Another")
    proposals = (await api.list_proposals(campaign.id)).proposals
    assert not checker.check("list_proposals", campaign_id=campaign.id).url.query
    assert {str(proposal.id) for proposal in proposals} == {
        accepted_one["id"],
        rejected_one["id"],
    }
    shown = next(proposal for proposal in proposals if str(proposal.id) == accepted_one["id"])
    accepted = await api.accept_proposal(
        shown.id, ProposalAcceptRequest(content_hash=shown.proposed_content_hash)
    )
    request = checker.check("accept_proposal", proposal_id=shown.id)
    assert json.loads(request.content) == {"content_hash": shown.proposed_content_hash}
    assert accepted.status == "accepted" and accepted.decided_by == TESTER
    rejected = await api.reject_proposal(
        rejected_one["id"], ProposalRejectRequest(reason="Not now")
    )
    request = checker.check("reject_proposal", proposal_id=rejected_one["id"])
    assert json.loads(request.content) == {"reason": "Not now"}
    assert rejected.status == "rejected" and rejected.decided_by == TESTER

    # --- Host stand-in: the signed webhooks ---
    sales = await api.send_sales(
        REF, SalesSnapshotRequest(tickets_sold=40, capacity=100, as_of=clock.now())
    )
    request = checker.check("send_sales", host_event_ref=REF)
    assert json.loads(request.content) == {
        "tickets_sold": 40,
        "capacity": 100,
        "as_of": _json_time(clock.now()),
    }
    assert sales.tickets_sold == 40
    moved = EVENT.model_copy(update={"venue": "The Great Hall"})
    change = await api.send_event_change(
        REF,
        EventChangeRequest(delivery_id="delivery-1", type=EventChangeType.UPDATED, event=moved),
    )
    request = checker.check("send_event_change", host_event_ref=REF)
    assert json.loads(request.content)["event"]["venue"] == "The Great Hall"
    assert change.status == "accepted" and change.facts_version == 2

    # --- The kill switch for the event ---
    stopped = await api.cancel_pending_for_event(REF)
    checker.check("cancel_pending_for_event", host_event_ref=REF)
    assert stopped.campaign_ids == [campaign.id] and stopped.cancelled_item_ids

    # Every method of the table was called, and the console called nothing else.
    assert checker.seen == set(CALLS)
    api_paths = {(request.method, request.url.path.split("/")[2]) for request in api_calls.requests}
    assert {segment for _, segment in api_paths} <= {
        "campaigns", "blobs", "items", "connections", "proposals", "events",
    }  # fmt: skip


async def test_a_host_event_ref_with_reserved_characters_stays_one_path_segment(
    console_app: FastAPI, api_calls: ApiCalls
) -> None:
    api: ApiClient = console_app.state.api.for_tester(TESTER)
    with pytest.raises(ApiError) as raised:
        await api.cancel_pending_for_event("evt:2026@hall~1")
    assert raised.value.status == 404
    assert api_calls.last.url.path == "/v1/events/evt:2026@hall~1/cancel-pending"


async def test_an_error_answer_becomes_one_exception_with_status_code_and_details(
    console_app: FastAPI,
    console_settings: ConsoleSettings,
    build_console: BuildConsole,
    campaign: dict[str, Any],
) -> None:
    api: ApiClient = console_app.state.api.for_tester(TESTER)
    item = find_item(campaign, "social", "x", "announce")
    # A hash that the page did not show: the api refuses, and nothing is approved.
    with pytest.raises(ApiError) as conflict:
        await api.approve(item["id"], ApproveRequest(content_hash="0" * 64, facts_version=1))
    assert (conflict.value.status, conflict.value.code) == (409, "hash_mismatch")
    assert conflict.value.details and not conflict.value.try_again
    after = (await api.get_campaign(campaign["id"])).items
    assert all(shown.status == "draft" and shown.approval is None for shown in after)

    with pytest.raises(ApiError) as invalid:
        await api.edit_content(item["id"], EditContentRequest(content={"no_such_field": 1}))
    assert invalid.value.status == 400 and isinstance(invalid.value.details, list)

    # A console with a wrong webhook secret: the api refuses its signature, as it refuses any
    # sender that is not the host.
    wrong = build_console(
        console_settings.model_copy(update={"inbound_webhook_secret": SecretStr("whsec_wrong")})
    )
    with pytest.raises(ApiError) as unsigned:
        await wrong.state.api.for_tester(TESTER).send_sales(
            campaign["host_event_ref"],
            SalesSnapshotRequest(tickets_sold=1, capacity=2, as_of="2026-10-02T09:00:00Z"),  # type: ignore[arg-type]  # pydantic reads the text
        )
    assert (unsigned.value.status, unsigned.value.code) == (401, "invalid_signature")


async def test_a_call_without_a_signed_in_tester_carries_no_actor(
    console_app: FastAPI, api_calls: ApiCalls
) -> None:
    api: ApiClient = console_app.state.api
    await api.list_campaigns()
    assert "X-Actor" not in api_calls.last.headers
    # `for_tester` gives a new client; the app's one stays without an actor.
    await api.for_tester(TESTER).list_campaigns()
    await api.list_campaigns()
    assert "X-Actor" not in api_calls.last.headers
