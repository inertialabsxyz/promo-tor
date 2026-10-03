"""EV-9 — Secrets stay secret, for the campaign agent (NFR-3).

The agent's provider key never appears in what a run records, in the audit trail, in a proposal
or in the logs — not even when the provider's error message carries it.
"""

import io
import logging
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from tests.agenting import agent_on, run_agent
from tests.helpers import Org

from promotor import observability
from promotor.config import Settings
from promotor.runtime import Runtime

API_KEY = "sk-ant-test-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"  # made up


@pytest.fixture
def settings(settings: Settings) -> Settings:
    return agent_on(settings, anthropic_api_key=SecretStr(API_KEY))


@pytest.fixture
def logs(settings: Settings) -> Iterator[io.StringIO]:
    """The redacting JSON log pipeline, as production configures it, written to a buffer."""
    stream = io.StringIO()
    observability.configure_logging(settings, stream=stream)
    yield stream
    logging.getLogger().handlers = []


async def test_a_model_error_that_carries_the_key_is_recorded_without_it(
    logs: io.StringIO, client: httpx.AsyncClient, org: Org, rt: Runtime, campaign: dict[str, Any]
) -> None:
    leak = RuntimeError(f"401 from the provider: x-api-key {API_KEY} is not valid")
    _, run = await run_agent(rt, campaign, [[("get_campaign", {})], leak])

    assert run.status == "error"
    assert run.error is not None and API_KEY not in run.error
    assert "[REDACTED]" in run.error
    audit = await client.get("/v1/audit", params={"action": "agent.run"}, headers=org.headers)
    assert audit.status_code == 200
    assert API_KEY not in audit.text
    # The error was logged, with its traceback, and the key is in neither.
    assert "agent_run_error" in logs.getvalue()
    assert API_KEY not in logs.getvalue()


async def test_the_key_is_never_in_what_the_model_is_sent(
    rt: Runtime, campaign: dict[str, Any]
) -> None:
    model, run = await run_agent(
        rt,
        campaign,
        [
            [
                ("get_campaign", {}),
                ("get_schedule", {}),
                ("get_metrics", {}),
                ("get_sales_pace", {}),
                ("get_proposal_history", {}),
            ]
        ],
    )
    assert run.status == "ok"
    sent = str([(request.system, request.messages) for request in model.requests])
    for secret in rt.settings.secret_values():
        assert secret not in sent
