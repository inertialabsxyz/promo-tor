"""The error shape and status codes of the public API (architecture §7). Frozen.

Every non-2xx response is `{"error": "<code>", "details": ...}`. Services raise the exceptions
below; `install_error_handlers` turns them — and FastAPI's own errors — into that shape.
"""

from typing import Any

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

log = structlog.get_logger(__name__)


class ApiError(Exception):
    """Base class for an error with a defined HTTP status and code."""

    status_code = 500
    code = "internal_error"

    def __init__(self, code: str | None = None, details: Any = None) -> None:
        super().__init__(code or self.code)
        if code is not None:
            self.code = code
        self.details = details


class ValidationFailed(ApiError):
    """`400`: the request is malformed or fails validation (never `422`)."""

    status_code = 400
    code = "validation_error"


class Unauthorized(ApiError):
    """`401`: bad or missing API key or webhook signature."""

    status_code = 401
    code = "unauthorized"


class NotFound(ApiError):
    """`404`: the resource does not exist in this organisation."""

    status_code = 404
    code = "not_found"


class Conflict(ApiError):
    """`409`: the resource's state, or the content hash sent, does not allow the action."""

    status_code = 409
    code = "conflict"


class UpstreamUnavailable(ApiError):
    """`502`: promo-kit is unreachable or returned something unusable."""

    status_code = 502
    code = "promokit_unavailable"


_STATUS_CODES = {
    400: "validation_error",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
}


def error_response(status_code: int, code: str, details: Any = None) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if status_code == 401 else None
    return JSONResponse(
        status_code=status_code, content={"error": code, "details": details}, headers=headers
    )


def _validation_details(exc: RequestValidationError) -> list[dict[str, Any]]:
    # `input` and `ctx` can echo what the caller sent — including a credential — so only the
    # location, message and type of each error are returned (EV-9).
    return [
        {"loc": list(error.get("loc", ())), "msg": error.get("msg"), "type": error.get("type")}
        for error in exc.errors()
    ]


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
        return error_response(exc.status_code, exc.code, exc.details)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return error_response(400, "validation_error", _validation_details(exc))

    @app.exception_handler(NotImplementedError)
    async def _not_implemented(request: Request, exc: NotImplementedError) -> JSONResponse:
        # A later phase's stub (architecture §3.1).
        return error_response(501, "not_implemented", str(exc) or None)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _STATUS_CODES.get(exc.status_code, "error")
        return error_response(exc.status_code, code)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        log.error("unhandled_error", exc_info=exc)
        return error_response(500, "internal_error")
