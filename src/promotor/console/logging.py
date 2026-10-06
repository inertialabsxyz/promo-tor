"""The console's own log configuration (architecture §19 item 62; EV-9).

`observability.py` imports `config` and the database library, so the console cannot use it. Logs
are one JSON object for each line. Each configured secret is masked in the complete line — the
message, the extra fields and the text of an exception — before it is written.
"""

import json
import logging
import re
import sys
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import TextIO

REDACTED = "[REDACTED]"

# Things that look like a credential wherever they appear: an `Authorization` header value and a
# webhook signature. The configured secrets are masked by value.
_SECRET_SHAPES = re.compile(r"(Bearer\s+[A-Za-z0-9._~+/=-]{8,}|v1=[0-9a-f]{64})")

# The attributes that every `LogRecord` has. All others came from `extra=`.
# `color_message` is uvicorn's copy of the message with terminal colours.
_STANDARD_ATTRIBUTES = frozenset(vars(logging.makeLogRecord({}))) | {
    "message",
    "asctime",
    "color_message",
}


class Masker:
    """Replaces each configured secret, and each credential shape, in a text."""

    def __init__(self, secrets: Iterable[str]) -> None:
        # Longest first: a secret that contains another one is masked completely.
        self._secrets = sorted({secret for secret in secrets if secret}, key=len, reverse=True)

    def mask(self, text: str) -> str:
        for secret in self._secrets:
            if secret in text:
                text = text.replace(secret, REDACTED)
        return _SECRET_SHAPES.sub(REDACTED, text)


class JsonFormatter(logging.Formatter):
    """One JSON object for each record, with every value masked before it is encoded."""

    def __init__(self, masker: Masker) -> None:
        super().__init__()
        self._masker = masker

    def format(self, record: logging.LogRecord) -> str:
        fields: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "event": record.getMessage(),
        }
        for key, value in vars(record).items():
            if key not in _STANDARD_ATTRIBUTES and key not in fields:
                fields[key] = value
        if record.exc_info:
            fields["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            fields["stack"] = self.formatStack(record.stack_info)
        return json.dumps({key: self._masked(value) for key, value in fields.items()})

    def _masked(self, value: object) -> object:
        if value is None or isinstance(value, bool | int | float):
            return value
        # Anything else is logged by its string form, which could hold a secret.
        return self._masker.mask(value if isinstance(value, str) else str(value))


def configure_logging(secrets: Iterable[str], *, stream: TextIO | None = None) -> None:
    """Send every log record of the process through one masking JSON handler."""
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter(Masker(secrets)))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO)
    # uvicorn gives its loggers handlers of their own; their records must be masked too. A
    # logger with no handler stays as it is: that is how `--no-access-log` stops the access log.
    for name in ("uvicorn", "uvicorn.access"):
        logger = logging.getLogger(name)
        if logger.handlers:
            logger.handlers = []
            logger.propagate = True
    # httpx logs each request URL at INFO; the console logs each api call itself.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
