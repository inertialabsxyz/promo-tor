"""The console's log configuration (architecture §19 item 62; EV-9)."""

import io
import json
import logging
from collections.abc import Iterator

import pytest

from promotor.console.logging import REDACTED, JsonFormatter, Masker, configure_logging

SECRETS = ["ptk_console-key-0123456789", "ana-access-code-0123456789", "whsec_console-0123456789"]


@pytest.fixture
def stream() -> Iterator[io.StringIO]:
    """A stream that holds what the console logs; the log configuration is put back after."""
    root = logging.getLogger()
    before = (list(root.handlers), root.level)
    names = ("httpx", "httpcore", "uvicorn", "uvicorn.error", "uvicorn.access")
    loggers = {name: logging.getLogger(name) for name in names}
    state = {name: (list(lg.handlers), lg.level, lg.propagate) for name, lg in loggers.items()}
    stream = io.StringIO()
    configure_logging(SECRETS, stream=stream)
    yield stream
    root.handlers, root.level = before[0], before[1]
    for name, (handlers, level, propagate) in state.items():
        loggers[name].handlers, loggers[name].level = handlers, level
        loggers[name].propagate = propagate


def _lines(stream: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_each_record_is_one_json_line_with_its_extra_fields(stream: io.StringIO) -> None:
    logging.getLogger("promotor.console.client").info(
        "api call", extra={"method": "GET", "path": "/campaigns", "status": 200}
    )
    (line,) = _lines(stream)
    assert line["event"] == "api call" and line["level"] == "info"
    assert line["logger"] == "promotor.console.client"
    assert (line["method"], line["path"], line["status"]) == ("GET", "/campaigns", 200)
    assert str(line["timestamp"]).endswith("+00:00")


def test_each_configured_secret_is_masked_wherever_it_is(stream: io.StringIO) -> None:
    log = logging.getLogger("some.library")
    for secret in SECRETS:
        log.warning("in the message: %s", secret)
        log.warning("in a field", extra={"field": secret, "nested": {"deep": [secret]}})
        try:
            raise ValueError(f"in an exception: {secret}")
        except ValueError:
            log.exception("failed")
        log.warning("in a stack", stack_info=True, extra={"note": f'quoted "{secret}"'})
    text = stream.getvalue()
    for secret in SECRETS:
        assert secret not in text
    lines = _lines(stream)
    assert len(lines) == 4 * len(SECRETS)
    assert lines[0]["event"] == f"in the message: {REDACTED}"
    assert lines[1]["field"] == REDACTED and REDACTED in str(lines[1]["nested"])
    assert "ValueError: in an exception: " + REDACTED in str(lines[2]["exception"])


def test_a_credential_shape_is_masked_without_configuration(stream: io.StringIO) -> None:
    log = logging.getLogger("httpcore.http11")
    log.warning("headers: Authorization: Bearer some-key-that-is-not-configured")
    log.warning("X-Promotor-Signature: t=1790000000,v1=%s", "ab" * 32)
    text = stream.getvalue()
    assert "some-key-that-is-not-configured" not in text and "ab" * 32 not in text
    assert text.count(REDACTED) == 2


def test_the_records_of_uvicorn_go_through_the_same_handler(stream: io.StringIO) -> None:
    # uvicorn sets its own handlers before it loads the app.
    for name in ("uvicorn", "uvicorn.access"):
        logging.getLogger(name).handlers = [logging.NullHandler()]
        logging.getLogger(name).propagate = False
    configure_logging(SECRETS, stream=stream)
    logging.getLogger("uvicorn.error").error(
        "failed with %s", SECRETS[0], extra={"color_message": f"coloured {SECRETS[0]}"}
    )
    logging.getLogger("uvicorn.access").info("GET /campaigns?message=%s", SECRETS[1])
    lines = _lines(stream)
    assert [line["logger"] for line in lines] == ["uvicorn.error", "uvicorn.access"]
    assert "color_message" not in lines[0]
    assert SECRETS[0] not in stream.getvalue() and SECRETS[1] not in stream.getvalue()


def test_an_access_log_that_uvicorn_turned_off_stays_off(stream: io.StringIO) -> None:
    # `--no-access-log` removes the handlers of the access logger and stops its propagation.
    access = logging.getLogger("uvicorn.access")
    access.handlers, access.propagate = [], False
    configure_logging(SECRETS, stream=stream)
    assert not access.hasHandlers()
    access.info("GET /campaigns?message=typed-by-staff")
    assert stream.getvalue() == ""


def test_the_longer_of_two_secrets_is_masked_completely() -> None:
    masker = Masker(["abcdef-0123", "abcdef-0123-and-more", "", ""])
    assert masker.mask("x abcdef-0123-and-more y abcdef-0123 z") == f"x {REDACTED} y {REDACTED} z"
    assert masker.mask("nothing here") == "nothing here"


def test_numbers_and_none_keep_their_type() -> None:
    record = logging.makeLogRecord(
        {"msg": "request", "status": 200, "tester": None, "ratio": 0.5, "ok": True}
    )
    line = json.loads(JsonFormatter(Masker([])).format(record))
    assert (line["status"], line["tester"], line["ratio"], line["ok"]) == (200, None, 0.5, True)
