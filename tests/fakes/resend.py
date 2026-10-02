"""A fake Resend, served through `httpx.MockTransport`. The real one is never called.

It answers the four endpoints the email adapter uses with the responses recorded in
`tests/fixtures/resend/`, keeps the broadcasts it was given, and records every request. Like the
fake channel it does not de-duplicate: sending a broadcast twice delivers it twice, so a test
that counts `deliveries` proves the *adapter and pipeline* send exactly once (EV-6).
"""

import json
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

HOST = "api.resend.com"
API_KEY = "re_test_Zk3vQ9pLm2Xa7Tn4Rb8Wc1Yd"  # made up
FIXTURES = Path(__file__).parent.parent / "fixtures" / "resend"


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text())


ERRORS: dict[str, dict[str, Any]] = fixture("errors")

CREATE = "create"
SEND = "send"
GET = "get"
METRICS = "metrics"


@dataclass(frozen=True)
class Call:
    """One request Resend received."""

    operation: str
    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    body: dict[str, Any] | None
    raw: bytes

    @property
    def text(self) -> str:
        """Everything the request carried except its credentials: URL and body."""
        query = "&".join(f"{key}={value}" for key, value in self.query.items())
        return f"{self.method} {self.path}?{query}\n{self.raw.decode()}"


@dataclass(frozen=True)
class _Step:
    """How the next call of one operation ends."""

    # Whether Resend acts on the request before it ends the way `outcome` says.
    applied: bool
    outcome: httpx.Response | Exception


class FakeResend:
    def __init__(self) -> None:
        self.api_keys = {API_KEY}
        # The error a request with any other key gets (a key of `ERRORS`).
        self.key_error = "restricted_api_key"
        self.unreachable = False
        # Repeat a rejected key in the error's message, to prove it is masked downstream.
        self.echo_rejected_key = False
        self.calls: list[Call] = []
        self.broadcasts: dict[str, dict[str, Any]] = {}
        # One entry per send Resend acted on: the broadcast as the segment receives it.
        self.deliveries: list[dict[str, Any]] = []
        self.metrics: dict[str, Any] = fixture("get_metrics")
        self._script: dict[str, deque[_Step]] = {}
        self._created = 0

    # --- scripting ---

    def fail(self, operation: str, error: str, *, applied: bool = False, times: int = 1) -> None:
        """The next call of `operation` is answered with a recorded error."""
        for _ in range(times):
            self.respond(operation, error_response(error), applied=applied)

    def respond(self, operation: str, response: httpx.Response, *, applied: bool = False) -> None:
        """The next call of `operation` is answered with `response`."""
        self._push(operation, _Step(applied, response))

    def time_out(self, operation: str, *, applied: bool) -> None:
        """The next call of `operation` gets no answer. `applied` says whether Resend acted."""
        self._push(operation, _Step(applied, httpx.ReadTimeout("resend did not answer")))

    def _push(self, operation: str, step: _Step) -> None:
        self._script.setdefault(operation, deque()).append(step)

    def set_status(self, broadcast_id: str, status: str) -> None:
        self.broadcasts[broadcast_id]["status"] = status

    def delete(self, broadcast_id: str) -> None:
        del self.broadcasts[broadcast_id]

    def of(self, operation: str) -> list[Call]:
        return [call for call in self.calls if call.operation == operation]

    # --- the transport handler ---

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.unreachable:
            raise httpx.ConnectError("resend is down", request=request)
        operation, broadcast_id = _route(request)
        body = json.loads(request.content) if request.content else None
        self.calls.append(
            Call(
                operation=operation,
                method=request.method,
                path=request.url.path,
                query=dict(request.url.params),
                headers=dict(request.headers),
                body=body,
                raw=request.content,
            )
        )
        if not request.headers.get("user-agent"):
            return httpx.Response(403, text="error code: 1010")
        authorization = request.headers.get("authorization", "")
        if not authorization:
            return error_response("missing_api_key")
        key = authorization.removeprefix("Bearer ")
        if key not in self.api_keys:
            return error_response(self.key_error, f" (key {key})" if self.echo_rejected_key else "")

        script = self._script.get(operation)
        step = script.popleft() if script else None
        response: httpx.Response | None = None
        if step is None or step.applied:
            response = self._apply(operation, broadcast_id, body or {})
        if step is not None:
            if isinstance(step.outcome, Exception):
                raise step.outcome
            return step.outcome
        assert response is not None
        return response

    def _apply(
        self, operation: str, broadcast_id: str | None, body: dict[str, Any]
    ) -> httpx.Response:
        if operation == CREATE:
            self._created += 1
            new_id = f"00000000-0000-4000-8000-{self._created:012d}"
            self.broadcasts[new_id] = {
                **fixture("get_broadcast"),
                "id": new_id,
                "name": body.get("name"),
                "audience_id": body.get("segment_id"),
                "segment_id": body.get("segment_id"),
                "from": body.get("from"),
                "subject": body.get("subject"),
                "html": body.get("html"),
                "text": None,
                "preview_text": None,
                "topic_id": None,
                "status": "draft",
            }
            return httpx.Response(200, json={**fixture("create_broadcast"), "id": new_id})
        if operation == METRICS:
            return httpx.Response(200, json=self.metrics)
        broadcast = self.broadcasts.get(broadcast_id or "")
        if broadcast is None:
            return error_response("not_found")
        if operation == SEND:
            broadcast["status"] = "queued"
            self.deliveries.append(dict(broadcast))
            return httpx.Response(200, json={**fixture("send_broadcast"), "id": broadcast["id"]})
        return httpx.Response(200, json=broadcast)


def error_response(name: str, suffix: str = "") -> httpx.Response:
    """A recorded error, with `suffix` added to its message."""
    error = ERRORS[name]
    return httpx.Response(error["statusCode"], json={**error, "message": error["message"] + suffix})


def _route(request: httpx.Request) -> tuple[str, str | None]:
    """The operation a request is, and the broadcast it names. Anything the adapter has no
    business calling — contacts, single emails, a broadcast's recipients — fails the test."""
    parts = request.url.path.strip("/").split("/")
    if request.method == "POST" and parts == ["broadcasts"]:
        return CREATE, None
    if request.method == "POST" and len(parts) == 3 and parts[0::2] == ["broadcasts", "send"]:
        return SEND, parts[1]
    if request.method == "GET" and len(parts) == 2 and parts[0] == "broadcasts":
        return GET, parts[1]
    if request.method == "GET" and parts == ["emails", "metrics"]:
        return METRICS, None
    raise AssertionError(f"unexpected Resend request: {request.method} {request.url}")
