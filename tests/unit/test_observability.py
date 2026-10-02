"""Log redaction and metrics (architecture §16; EV-9, NFR-5)."""

import io
import json
import logging

import structlog
from prometheus_client import generate_latest

from promotor import observability
from promotor.config import Settings
from promotor.observability import REDACTED, redact, redact_value


def _settings(**values: object) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def test_credential_shaped_keys_are_masked_whatever_their_value() -> None:
    event = redact(
        None,
        "info",
        {
            "event": "connect",
            "api_key": "re_123",
            "Authorization": "Bearer abc",
            "client_secret": "x",
            "access_token": "y",
            "password": "z",
            "nested": {"refresh_token": "r", "channel": "x", "list": [{"credentials": {"a": 1}}]},
        },
    )
    assert event["api_key"] == REDACTED
    assert event["Authorization"] == REDACTED
    assert event["client_secret"] == REDACTED
    assert event["access_token"] == REDACTED
    assert event["password"] == REDACTED
    assert event["nested"] == {
        "refresh_token": REDACTED,
        "channel": "x",
        "list": [{"credentials": REDACTED}],
    }
    assert event["event"] == "connect"


def test_token_counts_are_not_mistaken_for_credentials() -> None:
    event = redact(None, "info", {"input_tokens": 120, "output_tokens": 30, "token_budget": 5})
    assert event == {"input_tokens": 120, "output_tokens": 30, "token_budget": 5}


def test_known_secret_values_are_masked_wherever_they_appear() -> None:
    observability.register_secret("hunter2-very-secret")
    assert redact_value("failed with hunter2-very-secret in the URL") == (
        f"failed with {REDACTED} in the URL"
    )
    assert redact_value({"detail": ["x", "hunter2-very-secret"]}) == {"detail": ["x", REDACTED]}
    assert redact_value(b"hunter2-very-secret") == REDACTED


def test_credential_shaped_strings_are_masked_without_being_registered() -> None:
    text = (
        "Authorization: Bearer abcdefghijklmnop, key ptk_abcdefghijklmnopqrstuvwx, "
        "secret whsec_abcdefghijklmnopqrstuvwx, sig t=1,v1=" + "a" * 64
    )
    redacted = redact_value(text)
    for leaked in ("abcdefghijklmnop", "ptk_", "whsec_", "a" * 64):
        assert leaked not in redacted


def test_short_values_are_not_registered() -> None:
    observability.register_secret("promotor")
    assert redact_value("promotor.webhooks") == "promotor.webhooks"


def test_url_credentials_are_masked_whatever_their_length() -> None:
    assert redact_value("connect postgresql+psycopg://app:pw@db.test:5432/app failed") == (
        f"connect postgresql+psycopg://{REDACTED}@db.test:5432/app failed"
    )
    assert redact_value("see https://host.test/a:b and mail a@b.test") == (
        "see https://host.test/a:b and mail a@b.test"
    )


def test_logging_pipeline_redacts_structlog_and_stdlib_records() -> None:
    stream = io.StringIO()
    settings = _settings(
        promokit_api_key="pk-configured-secret",
        database_url="postgresql+psycopg://user:db-pass-secret@db.test/app",
    )
    observability.configure_logging(settings, stream=stream)
    try:
        structlog.get_logger("test").info(
            "calling", url="https://x.test?key=pk-configured-secret", api_key="anything"
        )
        logging.getLogger("thirdparty").warning("connect to %s failed", settings.database_url)
        try:
            raise RuntimeError("boom pk-configured-secret")
        except RuntimeError:
            structlog.get_logger("test").exception("failed")
    finally:
        logging.getLogger().handlers = []
        structlog.reset_defaults()

    output = stream.getvalue()
    assert "pk-configured-secret" not in output
    assert "db-pass-secret" not in output
    records = [json.loads(line) for line in output.splitlines()]
    assert records[0]["event"] == "calling"
    assert records[0]["api_key"] == REDACTED
    assert records[0]["level"] == "info" and "timestamp" in records[0]
    assert records[1]["logger"] == "thirdparty"
    assert "RuntimeError" in records[2]["exception"]


def test_correlation_id_is_bound_to_every_record() -> None:
    correlation = observability.bind_correlation_id(task="webhooks")
    try:
        context = structlog.contextvars.get_contextvars()
        assert context == {"correlation_id": correlation, "task": "webhooks"}
        assert observability.bind_correlation_id("given") == "given"
        assert "task" not in structlog.contextvars.get_contextvars()
    finally:
        structlog.contextvars.clear_contextvars()


def test_metrics_cover_what_nfr5_names() -> None:
    exposition = generate_latest(observability.REGISTRY).decode()
    for name in (
        "promotor_items_scheduled_total",
        "promotor_items_published_total",
        "promotor_items_failed_total",
        "promotor_publish_latency_seconds",
        "promotor_token_refresh_failures_total",
        "promotor_webhook_deliveries_total",
        "promotor_agent_runs_total",
        "promotor_proposals_total",
        "promotor_agent_tokens_total",
        "promotor_agent_cost_usd_total",
    ):
        assert f"# HELP {name}" in exposition
