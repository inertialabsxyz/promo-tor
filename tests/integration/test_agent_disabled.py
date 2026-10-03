"""With `Settings.agent_enabled` false, the agent does nothing and publishing is unaffected
(architecture §14.2, §15; NFR-6).

`PROMOTOR_AGENT_ENABLED=false pytest tests/integration -k agent_disabled` runs this module.
"""

from typing import Any

import httpx
import pytest
from tests.agenting import CHANGES, SALES, add_run, agent_runs, list_proposals
from tests.conftest import SignedPost
from tests.fakes.agent_model import FakeAgentModel
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.helpers import Org, find_item, get_item
from tests.scheduling import approve_and_publish_now, fake_channel, fake_only

from promotor import worker
from promotor.config import Settings
from promotor.runtime import Runtime


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return fake_only(settings).model_copy(update={"agent_enabled": False})


def test_agent_disabled_is_the_default() -> None:
    assert Settings.model_fields["agent_enabled"].default is False


async def test_agent_disabled_no_trigger_creates_a_run_and_publishing_is_unaffected(
    client: httpx.AsyncClient,
    org: Org,
    rt: Runtime,
    campaign: dict[str, Any],
    clock: FakeClock,
    host: FakeHost,
    signed_post: SignedPost,
) -> None:
    model = FakeAgentModel()
    rt.agent_model_override = model

    # Every trigger: a sales milestone, a published item, a failed item, a sell-out, and a
    # day of scheduled reviews.
    sales = await signed_post(
        SALES, {"tickets_sold": 95, "capacity": 100, "as_of": "2026-10-02T09:00:00Z"}
    )
    assert sales.status_code == 200, sales.text
    email = await approve_and_publish_now(client, org, find_item(campaign, "email"))
    failing = await approve_and_publish_now(
        client, org, find_item(campaign, "social", "x", "announce")
    )
    await worker.tick(rt, clock.now())
    await worker.wait_for_background()
    fake_channel(rt).fail_permanent()
    assert (await get_item(client, org, email["id"]))["status"] == "published"

    late = await approve_and_publish_now(client, org, find_item(campaign, "social", "x", "mid"))
    await worker.tick(rt, clock.now())
    await signed_post(CHANGES, {"delivery_id": "d-1", "type": "sold_out"})
    for _ in range(3):
        clock.advance(rt.settings.agent_run_interval_seconds)
        await worker.tick(rt, clock.now())
        await worker.wait_for_background()

    assert await agent_runs(rt) == []
    assert model.requests == []
    assert await list_proposals(client, org, campaign["id"]) == []

    # Publishing, failing and host notifications work as they did before the agent existed.
    statuses = {
        item["id"]: (await get_item(client, org, item["id"]))["status"]
        for item in (email, failing, late)
    }
    assert sorted(statuses.values()) == ["failed", "published", "published"]
    assert len(fake_channel(rt).posts) == 2
    assert len(host.of_type("item.published")) == 2
    assert len(host.of_type("item.failed")) == 1


async def test_agent_disabled_a_run_queued_earlier_is_not_started(
    rt: Runtime, campaign: dict[str, Any], clock: FakeClock
) -> None:
    model = FakeAgentModel()
    rt.agent_model_override = model
    await add_run(rt, campaign["id"])
    await worker.tick(rt, clock.now())
    await worker.wait_for_background()
    [run] = await agent_runs(rt)
    assert run.status == "pending"
    assert model.requests == []


async def test_agent_disabled_proposals_can_still_be_read(
    client: httpx.AsyncClient, org: Org, campaign: dict[str, Any]
) -> None:
    response = await client.get(f"/v1/campaigns/{campaign['id']}/proposals", headers=org.headers)
    assert response.status_code == 200
    assert response.json() == {"proposals": []}
