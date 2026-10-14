"""The console's pages, one module for each area (architecture §20.3, §20.4).

- `campaigns.py` — campaigns, items and the poster (Phase B.1b).
- `connections.py`, `proposals.py`, `standin.py` — Phase B.1c.

This module holds what every page module uses: the template renderer, the redirect after an
action, the `ApiClient` of the signed-in tester and the current time. A page module imports
these and adds only its own routes and its own templates.
"""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape

from promotor.console import actions, display, urls
from promotor.console.auth import FORM_TOKEN_FIELD
from promotor.console.client import ApiClient

TEMPLATES = Path(__file__).parent.parent / "templates"
# The query parameter that carries the result of an action to the page after the redirect.
MESSAGE_PARAMETER = "message"
MAX_MESSAGE_CHARS = 300


class TemplateError(RuntimeError):
    """A template was used incorrectly."""


def _fail(message: str) -> NoReturn:
    raise TemplateError(message)


# Every template escapes its values: a page shows content that promo-kit and staff wrote.
environment = Environment(
    loader=FileSystemLoader(TEMPLATES),
    autoescape=select_autoescape(default=True, default_for_string=True),
)
environment.globals.update(urls=urls, form_token_field=FORM_TOKEN_FIELD, fail=_fail)
# The words and the dates for people (`display.py`), and the actions that the status of an item
# permits (`actions.py`). They are globals, so that a macro has them without its context.
environment.globals.update(
    status_words=display.status_words,
    item_title=display.item_title,
    item_kind_line=display.item_kind_line,
    asset_words=display.asset_words,
    asset_progress=display.asset_progress,
    channel_words=display.channel_words,
    suggestion_words=display.suggestion_words,
    failure_words=display.failure_words,
    field_words=display.field_words,
    language_words=display.language_words,
    people_date=display.people_date,
    machine_date=display.machine_date,
    permitted_actions=actions.permitted,
    primary_action=actions.primary,
)

# The areas of the navigation, by the start of the path of a page.
_SUGGESTIONS_END = "/proposals"


def area(path: str) -> str:
    """The area of the navigation that a page is in: its item is marked as the current one."""
    if path.startswith(urls.CONNECTIONS):
        return "Connections"
    if path.startswith(urls.CAMPAIGNS):
        return "Suggestions" if _SUGGESTIONS_END in path else "Campaigns"
    return ""


def tester(request: Request) -> str | None:
    """The name of the signed-in tester. The session guard of `app.py` sets it."""
    name: str | None = getattr(request.state, "tester", None)
    return name


def api(request: Request) -> ApiClient:
    """The `ApiClient` for this request: each call carries the tester's name as `X-Actor`."""
    client: ApiClient = request.app.state.api
    name = tester(request)
    return client.for_tester(name) if name is not None else client


def now(request: Request) -> datetime:
    """The current time, from the app's one time source. Use it for `as_of`, not the system
    time: a test replaces the source with the fake clock."""
    source: Callable[[], datetime] = request.app.state.now
    return source()


def render(
    request: Request, template: str, *, status_code: int = 200, **context: Any
) -> HTMLResponse:
    """A page in the frame of `base.html`.

    The frame reads these optional values of `context`: `message` (the result of an action),
    `error` (an `ApiError` to show), `campaign_id` (adds the link to the suggestions of the
    campaign) and `suggestion_count` (the number of open suggestions, if the page read them).
    Without `message`, the frame shows the one that `redirect` put in the address.
    """
    values: dict[str, Any] = {
        "request": request,
        "tester": tester(request),
        "form_token": getattr(request.state, "form_token", None),
        "message": request.query_params.get(MESSAGE_PARAMETER, "")[:MAX_MESSAGE_CHARS] or None,
        "error": None,
        "campaign_id": None,
        "suggestion_count": None,
        "area": area(request.url.path),
        "organisation": getattr(request.app.state, "organisation", ""),
    }
    values.update(context)
    body = environment.get_template(template).render(values)
    return HTMLResponse(body, status_code=status_code)


def redirect(path: str, *, message: str | None = None) -> RedirectResponse:
    """Send the browser to a console page after an action (`303`, so the page is read with `GET`).

    `message` is shown on that page. It is in the address, so never put a secret in it. `path`
    can have a query and a fragment of its own (the tab of a campaign page and the item on it):
    the message is added to the query.
    """
    if message:
        parts = urlsplit(path)
        query = [*parse_qsl(parts.query), (MESSAGE_PARAMETER, message[:MAX_MESSAGE_CHARS])]
        path = urlunsplit(parts._replace(query=urlencode(query)))
    return RedirectResponse(path, status_code=303)
