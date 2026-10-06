"""Shared fixtures for the console tests (architecture §20.6).

The console app is driven with `httpx`, and its `ApiClient` is given an `httpx.ASGITransport` to
the real api app in the same process, with the fakes of `tests/conftest.py`. Thus the tests
prove the two apps together, and nothing listens on a port.

The fixtures are built on `rt` and `org` of `tests/conftest.py`: the console uses the API key and
the inbound webhook secret of `org`, and the time of the fake clock of `rt`. Thus the `campaign`
fixture and the helpers of `tests/scheduling.py` and `tests/agenting.py` act on the organisation
that the console shows, and the api accepts the console's webhook signature.

A test module in `tests/console/` gets these fixtures automatically. A module in
`tests/invariants/` imports them:

    from tests.console.conftest import *  # noqa: F403  (the console fixtures)

| Fixture | What it gives |
|---|---|
| `console` | an `httpx` client of the console, signed in as `TESTER` |
| `anonymous` | an `httpx` client of the console with no session |
| `read_form` | reads one form of a console page, with its form token and its values |
| `send_form` | sends a form that `read_form` gave, with changed values |
| `submit` | `read_form`, then `send_form` |
| `form_token` | the form token of a signed-in client, for a `POST` without a page |
| `sign_in` | signs a client in as a named tester |
| `api_calls` | each request that the console sent to the api |
| `console_logs` | each log line of the console, with `httpx` at `DEBUG` |
| `console_app`, `console_settings` | the app and its settings |
| `build_console`, `console_client` | another console app (other settings), and a client of an app |

Two functions, not fixtures: `console_routes(app)` gives every page and action route of an app,
and `console_path(pattern, campaign)` fills the pattern of a route with the IDs of a campaign.
"""

import io
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Protocol

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.routing import BaseRoute, Mount

from promotor.api.app import create_app as create_api_app
from promotor.console.app import create_app as create_console_app
from promotor.console.auth import FORM_TOKEN_FIELD, SESSION_COOKIE, build_auth
from promotor.console.settings import ConsoleSettings
from promotor.runtime import Runtime
from tests.helpers import Org

__all__ = [
    "API_URL",
    "CONSOLE_URL",
    "OTHER_TESTER",
    "OTHER_TESTER_CODE",
    "SESSION_SECRET",
    "TESTER",
    "TESTER_CODE",
    "ApiCalls",
    "PageForm",
    "anonymous",
    "api_calls",
    "api_transport",
    "build_console",
    "console",
    "console_app",
    "console_client",
    "console_logs",
    "console_path",
    "console_routes",
    "console_settings",
    "form_token",
    "read_form",
    "send_form",
    "sign_in",
    "submit",
]

# The session cookie is `Secure`, so the test client must use HTTPS to send it back.
CONSOLE_URL = "https://console.test"
API_URL = "http://api.test"

# Made up. `TESTER` is the tester of the `console` fixture.
TESTER = "ana"
TESTER_CODE = "ana-access-code-0123456789"
OTHER_TESTER = "ben"
OTHER_TESTER_CODE = "ben-access-code-9876543210"
SESSION_SECRET = "console-session-secret-0123456789abcdef"


class ApiCalls:
    """Each request that the console sent to the api, in order."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __len__(self) -> int:
        return len(self.requests)

    @property
    def last(self) -> httpx.Request:
        assert self.requests, "the console sent no request to the api"
        return self.requests[-1]

    def lines(self) -> list[str]:
        """`"<METHOD> <path>"` of each request, e.g. `"POST /v1/items/<id>/approve"`."""
        return [f"{request.method} {request.url.path}" for request in self.requests]

    def clear(self) -> None:
        self.requests.clear()


class _RecordingTransport(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport, calls: ApiCalls) -> None:
        self._inner = inner
        self._calls = calls

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self._calls.requests.append(request)
        return await self._inner.handle_async_request(request)


@pytest.fixture
def api_calls() -> ApiCalls:
    return ApiCalls()


@pytest.fixture
def api_transport(rt: Runtime, api_calls: ApiCalls) -> httpx.AsyncBaseTransport:
    """The console's way to the real api app, in the same process. It records each request."""
    return _RecordingTransport(httpx.ASGITransport(app=create_api_app(rt)), api_calls)


@pytest.fixture
def console_settings(org: Org) -> ConsoleSettings:
    return ConsoleSettings(
        _env_file=None,  # type: ignore[call-arg]  # pydantic-settings' own argument, not a field
        api_base_url=API_URL,
        api_key=org.api_key,
        inbound_webhook_secret=org.inbound_secret,
        testers=f"{TESTER}:{TESTER_CODE},{OTHER_TESTER}:{OTHER_TESTER_CODE}",
        session_secret=SESSION_SECRET,
    )


@pytest.fixture
def console_logs() -> Iterator[io.StringIO]:
    """Each log line of the console — its own records and every library's. `httpx` and
    `httpcore` are at `DEBUG`, so that what they log about each api call is there too."""
    stream = io.StringIO()
    root = logging.getLogger()
    before = (list(root.handlers), root.level)
    names = ("httpx", "httpcore", "sqlalchemy", "uvicorn", "uvicorn.error", "uvicorn.access")
    loggers = {name: logging.getLogger(name) for name in names}
    state = {name: (list(lg.handlers), lg.level, lg.propagate) for name, lg in loggers.items()}
    yield stream
    root.handlers, root.level = before[0], before[1]
    for name, (handlers, level, propagate) in state.items():
        loggers[name].handlers, loggers[name].level = handlers, level
        loggers[name].propagate = propagate


def console_routes(app: FastAPI) -> list[APIRoute]:
    """Every page and action route that a console app registers, those of the page routers
    included. A route of an unknown type fails the test: it would be outside the checks."""
    found: list[APIRoute] = []

    def walk(routes: list[BaseRoute]) -> None:
        for route in routes:
            # FastAPI keeps an included router as one entry that holds the router.
            included = getattr(route, "original_router", None)
            if isinstance(route, APIRoute):
                found.append(route)
            elif included is not None:
                assert not included.prefix, "a page router has no prefix: its paths are in urls"
                walk(included.routes)
            elif not isinstance(route, Mount):
                raise AssertionError(f"a console route of an unknown type: {route!r}")

    walk(app.routes)
    return found


def console_path(pattern: str, campaign: dict[str, Any] | None = None) -> str:
    """The path of one page or action for a route pattern of `urls`.

    With a campaign (the `campaign` fixture), the path has the IDs of that campaign, of its
    first item and of its poster, so the page is one of a real campaign. Without one, and for
    a proposal, the IDs are random.
    """
    items = campaign["items"] if campaign else []
    posters = [item for item in items if item["kind"] == "poster" and item["content"]]
    values = {
        "campaign_id": campaign["id"] if campaign else uuid.uuid4(),
        "item_id": items[0]["id"] if items else uuid.uuid4(),
        "proposal_id": uuid.uuid4(),
        "sha256": posters[0]["content"]["sha256"] if posters else "0" * 64,
        "asset": "social",
        "channel": "x",
    }
    # A parameter that is not here fails with a `KeyError`: add it, do not skip the route.
    return pattern.format(**values)


class _NotTheTestClient(logging.Filter):
    """Drops what `httpx` logs about the requests of the test itself to the console: the
    console did not write those lines."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not (record.name.startswith("httpx") and CONSOLE_URL in record.getMessage())


class BuildConsole(Protocol):
    def __call__(self, settings: ConsoleSettings) -> FastAPI: ...


@pytest.fixture
def build_console(
    rt: Runtime, api_transport: httpx.AsyncBaseTransport, console_logs: io.StringIO
) -> BuildConsole:
    """Builds a console app with the given settings, on the api app, the fake clock and the log
    stream of the test. Use it for a console with other testers or a wrong key."""

    def build(settings: ConsoleSettings) -> FastAPI:
        app = create_console_app(
            settings, transport=api_transport, now=rt.clock.now, log_stream=console_logs
        )
        for handler in logging.getLogger().handlers:
            handler.addFilter(_NotTheTestClient())
        # `create_app` makes `httpx` quiet for production; the tests read what it can log.
        for name in ("httpx", "httpcore"):
            logging.getLogger(name).setLevel(logging.DEBUG)
        # The api app is in this process, but its database is not a part of the console.
        logging.getLogger("sqlalchemy").setLevel(logging.WARNING)
        return app

    return build


@pytest.fixture
def console_app(build_console: BuildConsole, console_settings: ConsoleSettings) -> FastAPI:
    return build_console(console_settings)


class ConsoleClient(Protocol):
    def __call__(self, app: FastAPI | None = None) -> httpx.AsyncClient: ...


@pytest.fixture
async def console_client(console_app: FastAPI) -> AsyncIterator[ConsoleClient]:
    """Makes an `httpx` client of a console app (the app of `console_app` if none is given),
    with no session. It does not follow a redirect, so a test can read each answer."""
    clients: list[httpx.AsyncClient] = []

    def make(app: FastAPI | None = None) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app or console_app), base_url=CONSOLE_URL
        )
        clients.append(client)
        return client

    yield make
    for client in clients:
        await client.aclose()


SignIn = Callable[..., Awaitable[httpx.Response]]


@pytest.fixture
def sign_in() -> SignIn:
    """`await sign_in(client, name=TESTER, code=TESTER_CODE)` sends the login form."""

    async def do(
        client: httpx.AsyncClient, name: str = TESTER, code: str = TESTER_CODE
    ) -> httpx.Response:
        return await client.post("/login", data={"name": name, "code": code})

    return do


@pytest.fixture
def anonymous(console_client: ConsoleClient) -> httpx.AsyncClient:
    """A client of the console with no session."""
    return console_client()


@pytest.fixture
async def console(console_client: ConsoleClient, sign_in: SignIn) -> httpx.AsyncClient:
    """A client of the console, signed in as `TESTER`."""
    client = console_client()
    response = await sign_in(client)
    assert response.status_code == 303, response.text
    assert client.cookies.get(SESSION_COOKIE)
    return client


@pytest.fixture
def form_token(console_settings: ConsoleSettings) -> Callable[[httpx.AsyncClient], str]:
    """`form_token(client)` is the form token of a signed-in client. Use it for a `POST` that
    has no page to read the form from; otherwise use `submit`."""
    auth = build_auth(
        testers=console_settings.testers.get_secret_value(),
        session_secret=console_settings.session_secret.get_secret_value(),
        session_seconds=console_settings.session_seconds,
    )

    def token(client: httpx.AsyncClient) -> str:
        cookie = client.cookies.get(SESSION_COOKIE)
        assert cookie, "the client has no session"
        return auth.form_token(cookie)

    return token


# --- Forms ------------------------------------------------------------------------------------


@dataclass
class PageForm:
    """One form of a console page, as a browser has it: where it goes and what it sends."""

    action: str
    method: str
    # The values that the page put in the form: hidden fields, the form token, default values.
    fields: dict[str, str] = field(default_factory=dict)

    @property
    def token(self) -> str | None:
        return self.fields.get(FORM_TOKEN_FIELD)


class _FormParser(HTMLParser):
    """Collects each form of a page with the values a browser would send unchanged."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[PageForm] = []
        self._form: PageForm | None = None
        self._textarea: str | None = None
        self._select: str | None = None
        self._select_has_value = False
        self._option: dict[str, str | None] | None = None
        self._text = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "form":
            self._form = PageForm(
                action=values.get("action") or "", method=(values.get("method") or "get").lower()
            )
            self.forms.append(self._form)
            return
        if self._form is None:
            return
        name = values.get("name")
        if tag == "input" and name:
            kind = (values.get("type") or "text").lower()
            if kind in ("submit", "button", "image", "reset", "file"):
                return
            if kind in ("checkbox", "radio"):
                if "checked" in values:
                    self._form.fields[name] = values.get("value") or "on"
                return
            self._form.fields[name] = values.get("value") or ""
        elif tag == "textarea" and name:
            self._textarea, self._text = name, ""
        elif tag == "select" and name:
            self._select, self._select_has_value = name, False
        elif tag == "option" and self._select:
            self._option, self._text = values, ""

    def handle_data(self, data: str) -> None:
        self._text += data

    def handle_endtag(self, tag: str) -> None:
        if self._form is None:
            return
        if tag == "textarea" and self._textarea:
            # A browser drops one line break directly after the start tag.
            self._form.fields[self._textarea] = self._text.removeprefix("\n")
            self._textarea = None
        elif tag == "option" and self._select and self._option is not None:
            value = self._option.get("value")
            chosen = value if value is not None else self._text.strip()
            # The selected option, or the first one if none is selected.
            if "selected" in self._option or not self._select_has_value:
                self._form.fields[self._select] = chosen
                self._select_has_value = True
            self._option = None
        elif tag == "select":
            self._select = None
        elif tag == "form":
            self._form = None


def _forms_of(html: str) -> list[PageForm]:
    parser = _FormParser()
    parser.feed(html)
    return parser.forms


ReadForm = Callable[..., Awaitable[PageForm]]
SendForm = Callable[..., Awaitable[httpx.Response]]
Submit = Callable[..., Awaitable[httpx.Response]]


@pytest.fixture
def read_form(console: httpx.AsyncClient) -> ReadForm:
    """`await read_form(page, action, client=None)` gives the form of `page` that goes to
    `action`, with its form token and the values that the page showed.

    `page` is the path of a console page, or a response that a test already has (for example
    the page that an action answered with). The client is the signed-in `console` if none is
    given.
    """

    async def read(
        page: str | httpx.Response, action: str, *, client: httpx.AsyncClient | None = None
    ) -> PageForm:
        response = page if isinstance(page, httpx.Response) else await (client or console).get(page)
        forms = _forms_of(response.text)
        for form in forms:
            if form.action == action:
                return form
        found = [form.action for form in forms]
        raise AssertionError(
            f"no form with the action {action} on {response.url} "
            f"(status {response.status_code}); its forms go to {found}"
        )

    return read


@pytest.fixture
def send_form(console: httpx.AsyncClient) -> SendForm:
    """`await send_form(form, data=None, client=None)` sends a form that `read_form` gave.

    `data` replaces or adds values, as when a member of staff types in the form; a value of
    `None` removes the field. All other values go as the page showed them — the form token, and
    for an approval the `content_hash` and the `facts_version`.
    """

    async def send(
        form: PageForm,
        data: dict[str, Any] | None = None,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> httpx.Response:
        assert form.method == "post", f"the form to {form.action} is not a POST form"
        values: dict[str, Any] = {**form.fields, **(data or {})}
        sent = {name: value for name, value in values.items() if value is not None}
        return await (client or console).post(form.action, data=sent)

    return send


@pytest.fixture
def submit(read_form: ReadForm, send_form: SendForm) -> Submit:
    """`await submit(page, action, data=None, client=None)` reads the form of `page` that goes
    to `action` and sends it with its form token, as a browser does. See `read_form` and
    `send_form`; use the two separately to change something between the page and the action.
    """

    async def do(
        page: str | httpx.Response,
        action: str,
        data: dict[str, Any] | None = None,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> httpx.Response:
        form = await read_form(page, action, client=client)
        return await send_form(form, data, client=client)

    return do
