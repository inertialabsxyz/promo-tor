"""The console's FastAPI app (architecture §20.1, §20.2).

A process of its own: the third command of the image runs `create_app` (architecture §18). It
registers no router of `api/`. Each route is behind the session guard and the form token check,
which are one dependency of the app, so a page module cannot leave them out.
"""

import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

import httpx
from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from promotor.console import urls
from promotor.console.auth import (
    FORM_TOKEN_FIELD,
    SESSION_COOKIE,
    ConsoleAuth,
    build_auth,
)
from promotor.console.client import ApiClient, ApiError
from promotor.console.logging import configure_logging
from promotor.console.pages import campaigns, connections, proposals, render, standin
from promotor.console.settings import ConsoleSettings

STATIC = Path(__file__).parent / "static"
# The routes that need no session (§20.2). `/static/*` is a mount, which the guard does not see.
OPEN_PATHS = frozenset({urls.LOGIN, urls.HEALTHZ})
# The methods that change nothing. Every other method needs the form token.
SAFE_METHODS = frozenset({"GET", "HEAD"})
PAGE_ROUTERS = (campaigns.router, connections.router, proposals.router, standin.router)

# The Content-Security-Policy of each answer. The console loads only its own files: its style
# sheets, its one script (`static/progress.js`), the Inter font file and the poster images.
#
# - `script-src 'self'`: no script in a page and no script of another site.
# - `font-src 'self'`: the font file that the console hosts, and nothing more.
# - `style-src`: the style sheets of the console. `'unsafe-inline'` is there for one reason: an
#   email or a landing page is shown in a frame (`srcdoc`), which gets this policy, and its
#   HTML has styles of its own. Without them it is not shown as the recipient sees it. The
#   templates of the console have no `style` element and no `style` attribute.
# - `img-src`: the posters of the console, and the images that an email or a landing page in a
#   frame loads from its own address.
# - There is no `form-action`: the form that starts OAuth is answered with a redirect to the
#   platform, which that directive would stop.
CONTENT_SECURITY_POLICY = "; ".join(
    (
        "default-src 'none'",
        "script-src 'self'",
        "style-src 'self' 'unsafe-inline'",
        "font-src 'self'",
        "img-src 'self' data: https: http:",
        "base-uri 'none'",
        "frame-ancestors 'none'",
    )
)

_ERROR_TITLES = {
    400: "The request is not valid",
    401: "Sign in again",
    403: "The form is not valid",
    404: "Not found",
    405: "Not found",
}
_ERROR_TEXTS = {
    401: "There is no valid session. Sign in, then do the action again.",
    403: "The form did not come from a current page of the console. Load the page again, "
    "then send the form again.",
}

log = logging.getLogger(__name__)


class _LoginRequired(Exception):
    """A page request without a valid session: the browser goes to the login page."""


class _Refused(Exception):
    """A request that changes state without a valid session (`401`) or form token (`403`)."""

    def __init__(self, status_code: int) -> None:
        super().__init__(status_code)
        self.status_code = status_code


def _system_now() -> datetime:
    return datetime.now(UTC)


def create_app(
    settings: ConsoleSettings | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    now: Callable[[], datetime] | None = None,
    log_stream: TextIO | None = None,
) -> FastAPI:
    """Build the console app.

    With no argument, the settings come from the environment. A test gives the settings, the
    `httpx` transport of the `ApiClient` and the source of the current time. The console cannot
    import `clock.py` (architecture §3.2), so the time source is a function; the session expiry,
    the webhook signature and `as_of` all use it.
    """
    settings = settings or ConsoleSettings()
    current_time = now or _system_now
    # Raises `AuthConfigError`: the console does not start without a login (§20.2).
    auth = build_auth(
        testers=settings.testers.get_secret_value(),
        session_secret=settings.session_secret.get_secret_value(),
        session_seconds=settings.session_seconds,
    )
    configure_logging(
        [
            settings.api_key.get_secret_value(),
            settings.inbound_webhook_secret.get_secret_value(),
            auth.secret,
            *auth.testers.values(),
        ],
        stream=log_stream,
    )
    api = ApiClient(
        base_url=settings.api_base_url,
        api_key=settings.api_key.get_secret_value(),
        inbound_webhook_secret=settings.inbound_webhook_secret.get_secret_value(),
        now=current_time,
        transport=transport,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await api.aclose()

    async def guard(request: Request) -> None:
        """The session guard and the form token check, for every route (§20.2)."""
        if request.url.path in OPEN_PATHS:
            return
        cookie = request.cookies.get(SESSION_COOKIE)
        name = auth.verify(cookie, current_time().timestamp())
        safe = request.method in SAFE_METHODS
        if name is None or cookie is None:
            if safe:
                raise _LoginRequired
            raise _Refused(401)
        request.state.tester = name
        request.state.form_token = auth.form_token(cookie)
        if not safe:
            form = await request.form()
            token = form.get(FORM_TOKEN_FIELD)
            if not auth.check_form_token(cookie, token if isinstance(token, str) else None):
                raise _Refused(403)

    app = FastAPI(
        title="promo-tor console",
        lifespan=lifespan,
        dependencies=[Depends(guard)],
        # These pages would be routes outside the guard.
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.api = api
    app.state.now = current_time
    app.state.organisation = settings.organisation_name
    app.state.public_base_url = settings.public_base_url.rstrip("/")

    @app.middleware("http")
    async def log_request(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        started = time.monotonic()
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
        response.headers["X-Content-Type-Options"] = "nosniff"
        # The path only: the query can hold what a member of staff typed.
        log.info(
            "request",
            extra={
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "tester": getattr(request.state, "tester", None),
                "duration_ms": round((time.monotonic() - started) * 1000),
            },
        )
        return response

    _install_error_handlers(app)

    @app.get(urls.HEALTHZ)
    async def healthz() -> JSONResponse:
        return JSONResponse({"status": "ok"})

    @app.get(urls.LOGIN, response_class=HTMLResponse)
    async def login_page(request: Request) -> Response:
        cookie = request.cookies.get(SESSION_COOKIE)
        if auth.verify(cookie, current_time().timestamp()) is not None:
            return RedirectResponse(urls.CAMPAIGNS, status_code=303)
        return render(request, "login.html")

    @app.post(urls.LOGIN, response_class=HTMLResponse)
    async def login(request: Request) -> Response:
        form = await request.form()
        name, code = form.get("name"), form.get("code")
        if not (isinstance(name, str) and isinstance(code, str) and auth.check(name, code)):
            log.warning("login refused")
            # The page does not say which of the two is incorrect, and shows neither again.
            return render(request, "login.html", status_code=401, login_failed=True)
        return _signed_in(auth, name, current_time())

    @app.post(urls.LOGOUT)
    async def logout() -> Response:
        response = RedirectResponse(urls.LOGIN, status_code=303)
        response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, secure=True, samesite="lax")
        return response

    @app.get(urls.HOME)
    async def home() -> Response:
        return RedirectResponse(urls.CAMPAIGNS, status_code=303)

    for router in PAGE_ROUTERS:
        app.include_router(router)
    app.mount(urls.STATIC, StaticFiles(directory=STATIC), name="static")
    return app


def _signed_in(auth: ConsoleAuth, name: str, now: datetime) -> Response:
    response = RedirectResponse(urls.CAMPAIGNS, status_code=303)
    # A script cannot read the cookie, it goes over HTTPS only, and a form of another site
    # does not send it (§20.2).
    response.set_cookie(
        SESSION_COOKIE,
        auth.issue(name, now.timestamp()),
        max_age=auth.session_seconds,
        path="/",
        httponly=True,
        secure=True,
        samesite="lax",
    )
    log.info("login", extra={"tester": name})
    return response


def _error_page(request: Request, status_code: int, error: ApiError | None = None) -> Response:
    return render(
        request,
        "error.html",
        status_code=status_code,
        title=_ERROR_TITLES.get(status_code, "The request failed"),
        text=_ERROR_TEXTS.get(status_code),
        error=error,
    )


def _install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(_LoginRequired)
    async def login_required(request: Request, exc: _LoginRequired) -> Response:
        return RedirectResponse(urls.LOGIN, status_code=303)

    @app.exception_handler(_Refused)
    async def refused(request: Request, exc: _Refused) -> Response:
        return _error_page(request, exc.status_code)

    @app.exception_handler(ApiError)
    async def api_error(request: Request, exc: ApiError) -> Response:
        """An api error that a page did not handle itself: show its code and details."""
        # The api's own statuses pass through, except `401`: there it refused the console's key,
        # not the tester.
        status_code = exc.status if exc.status in (400, 404, 409) else 502
        return _error_page(request, status_code, exc)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        return _error_page(request, exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> Response:
        # The details of the validation are not shown: they can repeat what was sent.
        return _error_page(request, 400)

    @app.exception_handler(ValidationError)
    async def invalid_form(request: Request, exc: ValidationError) -> Response:
        """A page made a request model of `schemas/` from form values that the model refuses,
        and did not handle the error itself. The page shows the location and the message of each
        error, as the api does (architecture §7), and never the value that was typed."""
        details = [
            {"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]}
            for error in exc.errors(include_url=False, include_input=False, include_context=False)
        ]
        return _error_page(request, 400, ApiError(400, "validation_error", details))
