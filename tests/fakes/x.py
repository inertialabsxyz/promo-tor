"""A fake X, served through `httpx.MockTransport`. The real one is never called.

It answers the token endpoint and the four API calls the X adapter and OAuth provider use, with
the responses recorded in `tests/fixtures/x/`. It keeps the posts it was given and records every
request.

By default it does **not** refuse duplicate text, so a test that counts `posts` proves the
*adapter and pipeline* post exactly once (EV-6). `reject_duplicates` makes it behave as X does.

Like X, it stores a post's text with each URL replaced by a `t.co` link and with `&`, `<` and `>`
as HTML entities, hands out access tokens that stop working after two hours, and gives a new
refresh token on every refresh, ending the old one.
"""

import base64
import hashlib
import json
import re
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from tests.fakes.clock import FakeClock

API_HOST = "api.x.com"
AUTHORIZE_URL = "https://x.com/i/oauth2/authorize"
CLIENT_ID = "bXlfeF9jbGllbnRfaWQ6MTpjaQ"  # made up
CLIENT_SECRET = "xcs_Hq2Lw5Zr9Tn3Xc7Vb1Mk4JdP8sG6fY0a"  # made up
FIXTURES = Path(__file__).parent.parent / "fixtures" / "x"


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text())


ERRORS: dict[str, dict[str, Any]] = fixture("errors")

TOKEN = "token"
ME = "me"
CREATE = "create"
TIMELINE = "timeline"
METRICS = "metrics"

_URL = re.compile(r"https?://[^\s]*[A-Za-z0-9/]")


@dataclass(frozen=True)
class Call:
    """One request X received."""

    operation: str
    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    # The JSON body of an API call, or the form of a token request.
    body: dict[str, Any] | None
    raw: bytes


@dataclass(frozen=True)
class _Step:
    """How the next call of one operation ends."""

    # Whether X acts on the request before it ends the way `outcome` says.
    applied: bool
    outcome: httpx.Response | Exception


class FakeX:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.user: dict[str, str] = fixture("me")["data"]
        self.unreachable = False
        self.reject_duplicates = False
        # Posts X has taken but does not list yet.
        self.lists_new_posts = True
        # Repeat a rejected token in the error's detail, to prove it is masked downstream.
        self.echo_rejected_token = False
        self.calls: list[Call] = []
        # Every post X took, oldest first, as X stores it.
        self.posts: list[dict[str, Any]] = []
        # The text of each post exactly as it was sent.
        self.sent_texts: list[str] = []
        self.deleted: set[str] = set()
        self.metrics: dict[str, int] = fixture("get_post")["data"]["public_metrics"]
        # The query of every authorisation URL a user followed.
        self.authorizations: list[dict[str, str]] = []
        # Every token ever issued, working or not: none may leak (EV-9).
        self.issued_tokens: list[str] = []
        self._codes: dict[str, dict[str, str]] = {}
        self._access_tokens: dict[str, datetime] = {}
        self._refresh_tokens: set[str] = set()
        self._script: dict[str, deque[_Step]] = {}
        self._serial = 0

    # --- the user's side of OAuth ---

    def authorize(self, authorization_url: str) -> str:
        """The user follows the URL and grants access. Returns the code X redirects with."""
        url = urlsplit(authorization_url)
        assert f"{url.scheme}://{url.netloc}{url.path}" == AUTHORIZE_URL
        query = {name: values[0] for name, values in parse_qs(url.query).items()}
        assert query["response_type"] == "code"
        assert query["client_id"] == CLIENT_ID
        assert query["code_challenge_method"] == "S256"
        self.authorizations.append(query)
        code = self._new("code")
        self._codes[code] = query
        return code

    def revoke_access(self) -> None:
        """The user withdraws the app's access at X: no token works any more."""
        self._access_tokens.clear()
        self._refresh_tokens.clear()

    def end_refresh_tokens(self) -> None:
        """Refresh tokens stop working; access tokens live out their two hours."""
        self._refresh_tokens.clear()

    def end_access_tokens(self) -> None:
        """Access tokens stop working before their time; refresh tokens still work."""
        self._access_tokens.clear()

    # --- scripting ---

    def fail(self, operation: str, error: str, *, applied: bool = False, times: int = 1) -> None:
        """The next call of `operation` is answered with a recorded error."""
        for _ in range(times):
            self.respond(operation, error_response(error), applied=applied)

    def respond(self, operation: str, response: httpx.Response, *, applied: bool = False) -> None:
        """The next call of `operation` is answered with `response`."""
        self._push(operation, _Step(applied, response))

    def time_out(self, operation: str, *, applied: bool) -> None:
        """The next call of `operation` gets no answer. `applied` says whether X acted."""
        self._push(operation, _Step(applied, httpx.ReadTimeout("x did not answer")))

    def _push(self, operation: str, step: _Step) -> None:
        self._script.setdefault(operation, deque()).append(step)

    def of(self, operation: str) -> list[Call]:
        return [call for call in self.calls if call.operation == operation]

    def operations(self) -> list[str]:
        return [call.operation for call in self.calls]

    def add_post(self, text: str) -> dict[str, Any]:
        """A post made outside promo-tor (staff, at x.com)."""
        return self._create(text)

    # --- the transport handler ---

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.unreachable:
            raise httpx.ConnectError("x is down", request=request)
        operation, resource_id = _route(request)
        if operation == TOKEN:
            body: dict[str, Any] | None = {
                name: values[0] for name, values in parse_qs(request.content.decode()).items()
            }
        else:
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
        if operation != TOKEN:
            token = request.headers.get("authorization", "").removeprefix("Bearer ")
            expires_at = self._access_tokens.get(token)
            if expires_at is None or expires_at <= self.clock.now():
                suffix = f" (token {token})" if self.echo_rejected_token else ""
                return error_response("unauthorized", suffix)

        script = self._script.get(operation)
        step = script.popleft() if script else None
        response: httpx.Response | None = None
        if step is None or step.applied:
            response = self._apply(operation, resource_id, request, body or {})
        if step is not None:
            if isinstance(step.outcome, Exception):
                raise step.outcome
            return step.outcome
        assert response is not None
        return response

    def _apply(
        self, operation: str, resource_id: str | None, request: httpx.Request, body: dict[str, Any]
    ) -> httpx.Response:
        if operation == TOKEN:
            return self._token(request, body)
        if operation == ME:
            return httpx.Response(200, json={"data": self.user})
        if operation == CREATE:
            # Text only: the adapter has no business sending media, a poll or a reply.
            assert set(body) == {"text"}, body
            text = body["text"]
            if self.reject_duplicates and text in self.sent_texts:
                return error_response("duplicate")
            post = self._create(text)
            created = fixture("create_post")
            created["data"] = {
                "id": post["id"],
                "text": post["text"],
                "edit_history_post_ids": [post["id"]],
            }
            return httpx.Response(201, json=created)
        if operation == TIMELINE:
            return self._timeline(resource_id, dict(request.url.params))
        post_id = resource_id or ""
        if post_id in self.deleted or all(post["id"] != post_id for post in self.posts):
            missing = dict(ERRORS["post_not_found"])
            missing.pop("status")
            return httpx.Response(200, json=missing)
        found = fixture("get_post")
        found["data"].update(id=post_id, public_metrics=self.metrics)
        return httpx.Response(200, json=found)

    def _token(self, request: httpx.Request, form: dict[str, Any]) -> httpx.Response:
        expected = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
        if request.headers.get("authorization") != f"Basic {expected}":
            return error_response("client_invalid")
        if form.get("grant_type") == "authorization_code":
            granted = self._codes.pop(form.get("code", ""), None)
            if granted is None:
                return error_response("code_invalid")
            digest = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
            challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
            if challenge != granted["code_challenge"]:
                return error_response("code_invalid")
            if form.get("redirect_uri") != granted["redirect_uri"]:
                return error_response("code_invalid")
            scope = granted["scope"]
        elif form.get("grant_type") == "refresh_token":
            if form.get("refresh_token") not in self._refresh_tokens:
                return error_response("token_invalid")
            # Single use: the old refresh token ends here.
            self._refresh_tokens.discard(form["refresh_token"])
            scope = fixture("token")["scope"]
        else:
            return error_response("token_invalid")
        issued = fixture("token")
        access_token, refresh_token = self._new("at"), self._new("rt")
        self._access_tokens[access_token] = self.clock.now() + timedelta(
            seconds=issued["expires_in"]
        )
        self._refresh_tokens.add(refresh_token)
        issued.update(access_token=access_token, refresh_token=refresh_token, scope=scope)
        return httpx.Response(200, json=issued)

    def _new(self, kind: str) -> str:
        self._serial += 1
        value = f"{kind}{self._serial:03d}Zk3vQ9pLm2Xa7Tn4Rb8Wc1Yd{self._serial * 7919:06d}"
        if kind != "code":
            self.issued_tokens.append(value)
        return value

    def _create(self, text: str) -> dict[str, Any]:
        self._serial += 1
        post_id = str(1346889436626259968 + self._serial)
        stored, urls = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"), []
        for index, original in enumerate(_URL.findall(text)):
            short = f"https://t.co/{post_id[-6:]}{index}"
            stored = stored.replace(original.replace("&", "&amp;"), short, 1)
            urls.append({"url": short, "expanded_url": original, "display_url": original[8:]})
        post = {
            "id": post_id,
            "text": stored,
            "created_at": self.clock.now(),
            "edit_history_tweet_ids": [post_id],
            **({"entities": {"urls": urls}} if urls else {}),
        }
        self.posts.append(post)
        self.sent_texts.append(text)
        return post

    def _timeline(self, user_id: str | None, query: dict[str, str]) -> httpx.Response:
        assert user_id == self.user["id"], "the adapter may read only the connected account"
        assert 5 <= int(query["max_results"]) <= 100
        since = (
            datetime.fromisoformat(query["start_time"].replace("Z", "+00:00"))
            if "start_time" in query
            else None
        )
        listed = [
            {**post, "created_at": post["created_at"].strftime("%Y-%m-%dT%H:%M:%S.000Z")}
            for post in reversed(self.posts)
            if post["id"] not in self.deleted and (since is None or post["created_at"] >= since)
        ]
        if not listed or not self.lists_new_posts:
            return httpx.Response(200, json=fixture("user_posts_empty"))
        meta = {
            "result_count": len(listed),
            "newest_id": listed[0]["id"],
            "oldest_id": listed[-1]["id"],
        }
        return httpx.Response(200, json={"data": listed, "meta": meta})


def error_response(name: str, suffix: str = "") -> httpx.Response:
    """A recorded error, with `suffix` added to its detail."""
    error = dict(ERRORS[name])
    status = error["status"]
    if "detail" in error:
        error["detail"] += suffix
    else:
        # The OAuth errors and the legacy rate-limit body carry no `status` member.
        del error["status"]
    return httpx.Response(status, json=error)


def _route(request: httpx.Request) -> tuple[str, str | None]:
    """The operation a request is, and the user or post it names. Anything the adapter has no
    business calling — deleting a post, a search, another account's timeline — fails the test."""
    assert request.url.scheme == "https" and request.url.host == API_HOST, request.url
    parts = request.url.path.strip("/").split("/")
    if request.method == "POST" and parts == ["2", "oauth2", "token"]:
        return TOKEN, None
    if request.method == "GET" and parts == ["2", "users", "me"]:
        return ME, None
    if request.method == "POST" and parts == ["2", "tweets"]:
        return CREATE, None
    if request.method == "GET" and len(parts) == 4 and parts[0::3] == ["2", "tweets"]:
        if parts[1] == "users":
            return TIMELINE, parts[2]
    if request.method == "GET" and len(parts) == 3 and parts[:2] == ["2", "tweets"]:
        return METRICS, parts[2]
    raise AssertionError(f"unexpected X request: {request.method} {request.url}")
