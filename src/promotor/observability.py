"""Logging, secret redaction and metrics (architecture §16; NFR-5, EV-9).

Logs are structured JSON with a correlation ID per request and per worker task. Every log record
— structlog's and the standard library's — passes through `redact`, which masks credential-shaped
keys and any known secret value.
"""

import logging
import re
import sys
import uuid
from collections.abc import Mapping, MutableMapping
from typing import Any, TextIO

import structlog
from prometheus_client import CollectorRegistry, Counter, Histogram
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from promotor.config import Settings

REDACTED = "[REDACTED]"

# Keys whose value is always masked, whatever it is.
_SECRET_KEY = re.compile(
    r"(secret|token|password|passwd|api[_-]?key|authorization|credential|signature|verifier"
    r"|cookie|encryption[_-]?key)",
    re.IGNORECASE,
)
# Token *counts* (agent usage, NFR-5) are numbers worth logging, not credentials.
_COUNT_KEY = re.compile(r"^(input|output|total|agent)_tokens$|token_budget|tokens_used")
# Things that look like a credential wherever they appear in a string.
_SECRET_SHAPES = re.compile(
    r"(Bearer\s+[A-Za-z0-9._~+/=-]{8,}"  # an Authorization header value
    r"|ptk_[A-Za-z0-9_-]{16,}"  # a promo-tor API key
    r"|whsec_[A-Za-z0-9_-]{16,}"  # a webhook signing secret
    r"|v1=[0-9a-f]{64}"  # a webhook signature
    r"|(?<=://)[^/\s:@]+:[^/\s@]+(?=@))"  # user:password in a URL
)
# Shorter values would mask ordinary words (the Compose database password is "promotor").
_MIN_SECRET_LENGTH = 12

_known_secrets: set[str] = set()


def register_secret(value: str | None) -> None:
    """Mask this value wherever it appears in a log record from now on."""
    if value and len(value) >= _MIN_SECRET_LENGTH:
        _known_secrets.add(value)


def register_settings_secrets(settings: Settings) -> None:
    for value in settings.secret_values():
        register_secret(value)
    for url in (settings.database_url, settings.database_url_direct):
        if url:
            try:
                register_secret(make_url(url).password)
            except ArgumentError:
                continue


def is_secret_key(key: str) -> bool:
    return bool(_SECRET_KEY.search(key)) and not _COUNT_KEY.search(key)


def redact_text(value: str) -> str:
    for secret in _known_secrets:
        if secret in value:
            value = value.replace(secret, REDACTED)
    return _SECRET_SHAPES.sub(REDACTED, value)


def redact_value(value: Any) -> Any:
    """`value` with secrets masked, recursing into mappings and sequences."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, bytes):
        return redact_text(value.decode("utf-8", errors="replace"))
    if isinstance(value, Mapping):
        return {
            key: REDACTED if isinstance(key, str) and is_secret_key(key) else redact_value(item)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple | set | frozenset):
        return [redact_value(item) for item in value]
    if value is None or isinstance(value, bool | int | float):
        return value
    # Anything else is logged by its string form, which could embed a secret.
    return redact_text(str(value))


def redact(
    logger: Any, method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """structlog processor: mask credential-shaped keys and known secret values (EV-9)."""
    for key in list(event_dict):
        if key == "exc_info":
            continue
        if is_secret_key(key):
            event_dict[key] = REDACTED
        else:
            event_dict[key] = redact_value(event_dict[key])
    return event_dict


def _redact_rendered(
    logger: Any, method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Second pass, after tracebacks are rendered to text."""
    for key in ("exception", "stack"):
        if isinstance(event_dict.get(key), str):
            event_dict[key] = redact_text(event_dict[key])
    return event_dict


def configure_logging(settings: Settings, *, stream: TextIO | None = None) -> None:
    """Route structlog and standard-library logging through one redacting JSON pipeline."""
    register_settings_secrets(settings)
    shared: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.stdlib.ExtraAdder(),
        redact,
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        _redact_rendered,
    ]
    structlog.configure(
        processors=[*shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared,
            processors=[
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                structlog.processors.JSONRenderer(),
            ],
        )
    )
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO)
    # httpx logs each request URL at INFO; channel and promo-kit calls are logged by our own code.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def new_correlation_id() -> str:
    return uuid.uuid4().hex


def bind_correlation_id(correlation_id: str | None = None, **context: Any) -> str:
    """Start a fresh logging context for one request or one worker task."""
    correlation_id = correlation_id or new_correlation_id()
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(correlation_id=correlation_id, **context)
    return correlation_id


# --- Metrics (NFR-5) -------------------------------------------------------------------------

REGISTRY = CollectorRegistry()

ITEMS_SCHEDULED = Counter(
    "promotor_items_scheduled_total", "Items given a slot", ["channel"], registry=REGISTRY
)
ITEMS_PUBLISHED = Counter(
    "promotor_items_published_total", "Items published", ["channel"], registry=REGISTRY
)
ITEMS_FAILED = Counter(
    "promotor_items_failed_total",
    "Items that failed to publish",
    ["channel", "failure_code"],
    registry=REGISTRY,
)
PUBLISH_LATENCY_SECONDS = Histogram(
    "promotor_publish_latency_seconds",
    "Seconds between an item's scheduled time and its publication",
    ["channel"],
    buckets=(1, 5, 15, 30, 60, 120, 300, 900, 1800, 3600, 7200),
    registry=REGISTRY,
)
TOKEN_REFRESH_FAILURES = Counter(
    "promotor_token_refresh_failures_total",
    "Channel token refreshes that failed",
    ["channel"],
    registry=REGISTRY,
)
WEBHOOK_DELIVERIES = Counter(
    "promotor_webhook_deliveries_total",
    "Host webhook delivery attempts",
    ["outcome"],
    registry=REGISTRY,
)
AGENT_RUNS = Counter(
    "promotor_agent_runs_total", "Campaign agent runs", ["outcome"], registry=REGISTRY
)
PROPOSALS = Counter(
    "promotor_proposals_total",
    "Proposals created, accepted, rejected and expired",
    ["outcome"],
    registry=REGISTRY,
)
AGENT_TOKENS = Counter(
    "promotor_agent_tokens_total",
    "Tokens used by the campaign agent",
    ["direction"],
    registry=REGISTRY,
)
AGENT_COST_USD = Counter(
    "promotor_agent_cost_usd_total", "Campaign agent LLM cost in USD", registry=REGISTRY
)
