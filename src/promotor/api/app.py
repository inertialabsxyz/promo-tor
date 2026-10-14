"""The FastAPI app factory (architecture §7). Frozen.

Every router is registered here once — including later phases' routers, whose handlers call
service stubs that answer `501` until their owner lands (architecture §3.1).
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import structlog
from fastapi import FastAPI, Request, Response
from fastapi.openapi.utils import get_openapi

from promotor import __version__
from promotor.api.errors import install_error_handlers
from promotor.api.routes import (
    audit,
    blobs,
    campaigns,
    connections,
    events,
    health,
    items,
    proposals,
    sales,
    schedule,
)
from promotor.connections import oauth
from promotor.db.session import wait_for_database
from promotor.observability import bind_correlation_id, configure_logging
from promotor.runtime import Runtime, build_runtime
from promotor.schemas import ErrorResponse

API_PREFIX = "/v1"
CORRELATION_HEADER = "X-Request-ID"

log = structlog.get_logger(__name__)

V1_ROUTERS = (
    campaigns.router,
    items.router,
    blobs.router,
    events.router,
    audit.router,
    schedule.router,
    connections.router,
    sales.router,
    proposals.router,
)


def create_app(runtime: Runtime | None = None) -> FastAPI:
    """Build the app. Tests pass a `Runtime` with fakes; production builds one at startup."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owned = runtime is None
        rt = runtime or build_runtime()
        if owned:
            configure_logging(rt.settings)
            if rt.engine is not None:
                await wait_for_database(rt.engine)
        app.state.runtime = rt
        try:
            yield
        finally:
            # A refresh whose request was cancelled still stores its tokens (architecture §13).
            await oauth.wait_for_refreshes()
            if owned:
                await rt.aclose()

    app = FastAPI(
        title="promo-tor",
        version=__version__,
        description="Takes a promo kit through review and approval, then publishes it on schedule.",
        lifespan=lifespan,
        # No user interface in Phase A (requirements §3): the interactive documentation pages are
        # not served. The OpenAPI document itself stays at `/openapi.json`.
        docs_url=None,
        redoc_url=None,
    )
    if runtime is not None:
        # Available without running the lifespan (e.g. under httpx's ASGITransport in tests).
        app.state.runtime = runtime

    @app.middleware("http")
    async def correlation_id(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        correlation = bind_correlation_id(
            request.headers.get(CORRELATION_HEADER, "")[:100] or None,
            method=request.method,
            path=request.url.path,
        )
        response = await call_next(request)
        response.headers[CORRELATION_HEADER] = correlation
        log.info("request", status=response.status_code)
        return response

    install_error_handlers(app)
    app.include_router(health.router)
    for router in V1_ROUTERS:
        app.include_router(router, prefix=API_PREFIX)
    app.openapi = lambda: _openapi(app)  # type: ignore[method-assign]  # FastAPI's documented way to customise the schema
    return app


def _openapi(app: FastAPI) -> dict[str, Any]:
    """The OpenAPI document, with FastAPI's default `422` replaced by this API's `400`."""
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title, version=app.version, description=app.description, routes=app.routes
    )
    components = schema.setdefault("components", {}).setdefault("schemas", {})
    components["ErrorResponse"] = ErrorResponse.model_json_schema()
    for name in ("HTTPValidationError", "ValidationError"):
        components.pop(name, None)
    error = {
        "description": "Error",
        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorResponse"}}},
    }
    for path in schema.get("paths", {}).values():
        for operation in path.values():
            responses = operation.get("responses", {})
            if responses.pop("422", None) is not None:
                responses["400"] = error
    app.openapi_schema = schema
    return schema
