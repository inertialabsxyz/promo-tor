"""A fake Instagram, served through `httpx.MockTransport`. The real one is never called.

It answers the token endpoints and the Graph API calls the Instagram adapter and OAuth provider
use, with the responses recorded in `tests/fixtures/instagram/`. It keeps the containers and the
posts it was given and records every request.

Like Instagram, it downloads the image of a container from its public URL (through `fetch`),
takes only a JPEG, publishes a container into a post, expires a container after 24 hours, counts
the posts of the last 24 hours against the publishing limit, and gives long-lived tokens that
stop working after 60 days.

It does **not** refuse to publish a container a second time — it makes a second post — so a
test that counts `posts` proves the *adapter and pipeline* publish exactly once (EV-6).
"""

import json
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from tests.fakes.clock import FakeClock

AUTHORIZE_URL = "https://www.instagram.com/oauth/authorize"
TOKEN_HOST = "api.instagram.com"
GRAPH_HOST = "graph.instagram.com"
HOSTS = (TOKEN_HOST, GRAPH_HOST)
API_VERSION = "v25.0"
APP_ID = "990602627938098"  # made up
APP_SECRET = "igs_a1f4c8e2b7d94f06a3c5e9b1d2f7084c"  # made up
FIXTURES = Path(__file__).parent.parent / "fixtures" / "instagram"

SHORT_LIVED_SECONDS = 3600
CONTAINER_LIFETIME = timedelta(hours=24)
QUOTA_WINDOW = timedelta(hours=24)


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text())


ERRORS: dict[str, dict[str, Any]] = fixture("errors")

TOKEN = "token"
EXCHANGE = "exchange"
REFRESH = "refresh"
ME = "me"
LIMIT = "limit"
CREATE = "create"
STATUS = "status"
PUBLISH = "publish"
MEDIA = "media"
LIST = "list"
INSIGHTS = "insights"

# The calls that carry the token as a query parameter, as Instagram documents them.
_QUERY_TOKEN = (EXCHANGE, REFRESH)


@dataclass(frozen=True)
class Call:
    """One request Instagram received."""

    operation: str
    method: str
    host: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    # The JSON body of an API call, or the form of a token request.
    body: dict[str, Any] | None
    raw: bytes


@dataclass(frozen=True)
class _Step:
    """How the next call of one operation ends."""

    # Whether Instagram acts on the request before it ends the way `outcome` says.
    applied: bool
    outcome: httpx.Response | Exception


class FakeInstagram:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.account: dict[str, str] = dict(fixture("me")["data"][0])
        self.unreachable = False
        # Posts Instagram has published but does not list yet.
        self.lists_new_media = True
        # How many status reads say `IN_PROGRESS` before a new container is `FINISHED`.
        self.preparation_polls = 0
        # Give the token and `/me` answers without the `data` list, as the API also does.
        self.flat_answers = False
        # Repeat a rejected token in the error's message, to prove it is masked downstream.
        self.echo_rejected_token = False
        # Downloads the image of a container from its public URL; None if nothing is there.
        self.fetch: Callable[[str], bytes | None] = lambda url: None
        self.quota_total: int = fixture("content_publishing_limit")["data"][0]["config"][
            "quota_total"
        ]
        self.insights_ready = True
        self.metrics: dict[str, int] = {
            row["name"]: row["values"][0]["value"] for row in fixture("insights")["data"]
        }
        self.calls: list[Call] = []
        self.containers: dict[str, dict[str, Any]] = {}
        # Every post, oldest first.
        self.posts: list[dict[str, Any]] = []
        self.deleted: set[str] = set()
        # The query of every authorisation URL a user followed.
        self.authorizations: list[dict[str, str]] = []
        # Every token ever issued, working or not: none may leak (EV-9).
        self.issued_tokens: list[str] = []
        self._codes: dict[str, dict[str, str]] = {}
        self._tokens: dict[str, datetime] = {}
        self._short_lived: set[str] = set()
        self._script: dict[str, deque[_Step]] = {}
        self._serial = 0

    # --- the user's side of OAuth ---

    def authorize(self, authorization_url: str) -> str:
        """The user follows the URL and grants access. Returns the code Instagram redirects
        with."""
        url = urlsplit(authorization_url)
        assert f"{url.scheme}://{url.netloc}{url.path}" == AUTHORIZE_URL
        query = {name: values[0] for name, values in parse_qs(url.query).items()}
        assert query["response_type"] == "code"
        assert query["client_id"] == APP_ID
        self.authorizations.append(query)
        code = self._new("code")
        self._codes[code] = query
        return code

    def revoke_access(self) -> None:
        """The user removes the app at Instagram: no token works any more."""
        self._tokens.clear()

    # --- scripting ---

    def fail(self, operation: str, error: str, *, applied: bool = False, times: int = 1) -> None:
        """The next call of `operation` is answered with a recorded error."""
        for _ in range(times):
            self.respond(operation, error_response(error), applied=applied)

    def respond(self, operation: str, response: httpx.Response, *, applied: bool = False) -> None:
        """The next call of `operation` is answered with `response`."""
        self._push(operation, _Step(applied, response))

    def time_out(self, operation: str, *, applied: bool) -> None:
        """The next call of `operation` gets no answer. `applied` says whether Instagram
        acted."""
        self._push(operation, _Step(applied, httpx.ReadTimeout("instagram did not answer")))

    def _push(self, operation: str, step: _Step) -> None:
        self._script.setdefault(operation, deque()).append(step)

    def of(self, operation: str) -> list[Call]:
        return [call for call in self.calls if call.operation == operation]

    def operations(self) -> list[str]:
        return [call.operation for call in self.calls]

    def add_post(self, caption: str) -> dict[str, Any]:
        """A post made outside promo-tor (staff, in the Instagram app). It does not count
        against the API's publishing limit."""
        return self._post(caption, image_url=None, by_api=False)

    def published_by_api(self) -> int:
        """The posts the API published in the last 24 hours."""
        since = self.clock.now() - QUOTA_WINDOW
        return sum(1 for post in self.posts if post["by_api"] and post["created_at"] > since)

    # --- the transport handler ---

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.unreachable:
            raise httpx.ConnectError("instagram is down", request=request)
        operation, resource_id = self._route(request)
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
                host=request.url.host,
                path=request.url.path,
                query=dict(request.url.params),
                headers=dict(request.headers),
                body=body,
                raw=request.content,
            )
        )
        if operation != TOKEN:
            if operation in _QUERY_TOKEN:
                # No header: these two calls carry the token where Instagram documents it.
                assert "authorization" not in request.headers
                token = request.url.params.get("access_token", "")
            else:
                # Every other call keeps the token out of the URL.
                assert "access_token" not in request.url.params
                token = request.headers.get("authorization", "").removeprefix("Bearer ")
            expires_at = self._tokens.get(token)
            if expires_at is None or expires_at <= self.clock.now():
                suffix = f" (token {token})" if self.echo_rejected_token else ""
                return error_response("token_invalid", suffix)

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
        query = dict(request.url.params)
        if operation == TOKEN:
            return self._short_lived_token(body)
        if operation == EXCHANGE:
            assert query["grant_type"] == "ig_exchange_token"
            if query.get("client_secret") != APP_SECRET:
                return error_response("client_invalid")
            if query["access_token"] not in self._short_lived:
                return error_response("token_invalid")
            return self._long_lived_token(replaces=query["access_token"])
        if operation == REFRESH:
            assert query["grant_type"] == "ig_refresh_token"
            # The app secret has no business in a refresh.
            assert "client_secret" not in query
            if query["access_token"] in self._short_lived:
                return error_response("token_invalid")
            return self._long_lived_token(replaces=query["access_token"])
        if operation == ME:
            assert query["fields"] == "user_id,username,account_type"
            return httpx.Response(200, json=self._wrap(self.account))
        if operation != INSIGHTS and resource_id in (None, self.account["user_id"]):
            return self._account_call(operation, query, body)
        return self._object_call(operation, resource_id or "", query)

    def _account_call(
        self, operation: str, query: dict[str, str], body: dict[str, Any]
    ) -> httpx.Response:
        if operation == LIMIT:
            answer = fixture("content_publishing_limit")
            answer["data"][0]["quota_usage"] = self.published_by_api()
            answer["data"][0]["config"]["quota_total"] = self.quota_total
            return httpx.Response(200, json=answer)
        if operation == CREATE:
            # An image and its caption, and nothing staff did not approve: no tags, no
            # location, no collaborators.
            assert set(body) == {"image_url", "caption"}, body
            return self._create(body["image_url"], body["caption"])
        if operation == PUBLISH:
            assert set(body) == {"creation_id"}, body
            return self._publish(body["creation_id"])
        assert operation == LIST, operation
        assert query["fields"] == "id,caption,permalink,timestamp"
        since = datetime.fromtimestamp(int(query["since"]), UTC) if "since" in query else None
        listed = [
            {
                "id": post["id"],
                "caption": post["caption"],
                "permalink": post["permalink"],
                "timestamp": post["created_at"].strftime("%Y-%m-%dT%H:%M:%S+0000"),
            }
            for post in reversed(self.posts)
            if post["id"] not in self.deleted and (since is None or post["created_at"] >= since)
        ]
        if not self.lists_new_media:
            listed = []
        answer = fixture("user_media")
        answer["data"] = listed[: int(query.get("limit", "25"))]
        return httpx.Response(200, json=answer)

    def _object_call(self, operation: str, object_id: str, query: dict[str, str]) -> httpx.Response:
        post = next((post for post in self.posts if post["id"] == object_id), None)
        if post is not None and object_id in self.deleted:
            post = None
        if operation == INSIGHTS:
            if post is None:
                return error_response("no_such_object")
            answer = fixture("insights")
            asked = query["metric"].split(",")
            answer["data"] = [
                {**row, "values": [{"value": self.metrics[row["name"]]}]}
                for row in answer["data"]
                if row["name"] in asked and row["name"] in self.metrics and self.insights_ready
            ]
            return httpx.Response(200, json=answer)
        if post is not None:
            assert query["fields"] == "permalink"
            return httpx.Response(200, json={"permalink": post["permalink"], "id": post["id"]})
        container = self.containers.get(object_id)
        if container is None:
            return error_response("no_such_object")
        assert query["fields"] == "status_code,status"
        answer = fixture("container_status")
        status = self._status(container)
        answer.update(id=object_id, status_code=status)
        if status != "FINISHED":
            answer["status"] = container.get("error") or status.title().replace("_", " ")
        return httpx.Response(200, json=answer)

    # --- tokens ---

    def _short_lived_token(self, form: dict[str, Any]) -> httpx.Response:
        if form.get("client_id") != APP_ID or form.get("client_secret") != APP_SECRET:
            return error_response("client_invalid")
        if form.get("grant_type") != "authorization_code":
            return error_response("code_invalid")
        granted = self._codes.pop(form.get("code", ""), None)
        if granted is None or form.get("redirect_uri") != granted["redirect_uri"]:
            return error_response("code_invalid")
        token = self._new("IGs")
        self._tokens[token] = self.clock.now() + timedelta(seconds=SHORT_LIVED_SECONDS)
        self._short_lived.add(token)
        answer = dict(fixture("short_lived_token")["data"][0])
        answer.update(
            access_token=token, user_id=self.account["user_id"], permissions=granted["scope"]
        )
        return httpx.Response(200, json=self._wrap(answer))

    def _long_lived_token(self, *, replaces: str) -> httpx.Response:
        issued = fixture("long_lived_token")
        token = self._new("IGl")
        self._tokens.pop(replaces, None)
        self._tokens[token] = self.clock.now() + timedelta(seconds=issued["expires_in"])
        issued["access_token"] = token
        return httpx.Response(200, json=issued)

    def _wrap(self, answer: dict[str, Any]) -> dict[str, Any]:
        return answer if self.flat_answers else {"data": [answer]}

    def _new(self, kind: str) -> str:
        self._serial += 1
        value = f"{kind}{self._serial:03d}Qm7xT2vLp9Kc4Wd8Rn1Zb6Yh{self._serial * 7919:06d}"
        if kind != "code":
            self.issued_tokens.append(value)
        return value

    # --- containers and posts ---

    def _create(self, image_url: str, caption: str) -> httpx.Response:
        self._serial += 1
        container_id = str(17889455560051444 + self._serial)
        image = self.fetch(image_url)
        error = None
        if image is None:
            error = "Error: The media could not be fetched from this URI."
        elif not image.startswith(b"\xff\xd8\xff"):
            error = "Error: Unsupported image format. JPEG is the only image format supported."
        self.containers[container_id] = {
            "id": container_id,
            "image_url": image_url,
            "image": image,
            "caption": caption,
            "created_at": self.clock.now(),
            "polls_left": self.preparation_polls,
            "error": error,
            "published": False,
        }
        created = fixture("create_container")
        created["id"] = container_id
        return httpx.Response(200, json=created)

    def _status(self, container: dict[str, Any]) -> str:
        if container["published"]:
            return "PUBLISHED"
        if container["error"]:
            return "ERROR"
        if container["created_at"] + CONTAINER_LIFETIME <= self.clock.now():
            return "EXPIRED"
        if container["polls_left"] > 0:
            container["polls_left"] -= 1
            return "IN_PROGRESS"
        return "FINISHED"

    def _publish(self, container_id: str) -> httpx.Response:
        container = self.containers.get(container_id)
        if container is None:
            return error_response("no_such_object")
        if container["error"] or container["polls_left"] > 0:
            return error_response("media_not_ready")
        if container["created_at"] + CONTAINER_LIFETIME <= self.clock.now():
            return error_response("no_such_object")
        if self.published_by_api() >= self.quota_total:
            return error_response("publishing_limit")
        container["published"] = True
        post = self._post(container["caption"], image_url=container["image_url"], by_api=True)
        post["image"] = container["image"]
        published = fixture("media_publish")
        published["id"] = post["id"]
        return httpx.Response(200, json=published)

    def _post(self, caption: str, *, image_url: str | None, by_api: bool) -> dict[str, Any]:
        self._serial += 1
        media_id = str(17920238422030506 + self._serial)
        post = {
            "id": media_id,
            "caption": caption,
            "image_url": image_url,
            "permalink": f"https://www.instagram.com/p/DAb{self._serial:04d}GhIj/",
            "created_at": self.clock.now(),
            "by_api": by_api,
        }
        self.posts.append(post)
        return post

    def _route(self, request: httpx.Request) -> tuple[str, str | None]:
        """The operation a request is, and the account, container or post it names. Anything
        the adapter has no business calling — deleting a post, comments, messages, another
        account — fails the test."""
        url, method = request.url, request.method
        assert url.scheme == "https" and url.host in HOSTS, url
        parts = url.path.strip("/").split("/")
        if url.host == TOKEN_HOST:
            if method == "POST" and parts == ["oauth", "access_token"]:
                return TOKEN, None
        elif method == "GET" and parts == ["access_token"]:
            return EXCHANGE, None
        elif method == "GET" and parts == ["refresh_access_token"]:
            return REFRESH, None
        elif parts[0] == API_VERSION:
            rest = parts[1:]
            if method == "GET" and rest == ["me"]:
                return ME, None
            if method == "GET" and len(rest) == 1:
                is_post = any(post["id"] == rest[0] for post in self.posts)
                return (MEDIA if is_post else STATUS), rest[0]
            if len(rest) == 2:
                assert rest[1] == "insights" or rest[0] == self.account["user_id"], (
                    "the adapter may use only the connected account"
                )
                operation = {
                    ("GET", "content_publishing_limit"): LIMIT,
                    ("POST", "media"): CREATE,
                    ("POST", "media_publish"): PUBLISH,
                    ("GET", "media"): LIST,
                    ("GET", "insights"): INSIGHTS,
                }.get((method, rest[1]))
                if operation is not None:
                    return operation, rest[0]
        raise AssertionError(f"unexpected Instagram request: {method} {url}")


def error_response(name: str, suffix: str = "") -> httpx.Response:
    """A recorded error, with `suffix` added to its message."""
    body = json.loads(json.dumps(ERRORS[name]))
    status = body.pop("status")
    if isinstance(body.get("error"), dict):
        body["error"]["message"] += suffix
    else:
        body["error_message"] += suffix
    return httpx.Response(status, json=body)
