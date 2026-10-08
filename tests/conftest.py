"""Shared fixtures (architecture §17).

- The clock is `FakeClock`; promo-kit and the host are fakes behind `httpx.MockTransport`. No test
  reaches a real service.
- Integration and invariant tests run against the Compose Postgres (`make db-up`). The tables are
  created once per run in a throwaway schema, and every test starts with all of them empty.
  Unit tests request none of the database fixtures and need no database.
"""

import json
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from promotor import auth
from promotor.config import Settings
from promotor.db.models import Base
from promotor.runtime import Runtime
from tests.fakes import promokit as fake_promokit
from tests.fakes.clock import FakeClock
from tests.fakes.host import FakeHost
from tests.fakes.promokit import FakePromoKit
from tests.helpers import Org, make_org

ENCRYPTION_KEY = Fernet.generate_key().decode()


def _database_url() -> str:
    # PROMOTOR_DATABASE_URL, or the Compose default.
    return Settings(_env_file=None).database_url  # type: ignore[call-arg]


@pytest.fixture(scope="session")
def db_schema() -> Iterator[str]:
    """A throwaway schema holding every table, dropped at the end of the run."""
    schema = f"test_{uuid.uuid4().hex[:12]}"
    engine = create_engine(_database_url(), poolclass=NullPool)
    try:
        with engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(text(f'SET search_path TO "{schema}"'))
            Base.metadata.create_all(connection)
    except OperationalError as exc:
        pytest.fail(f"Postgres is not reachable ({exc.orig}). Start it with `make db-up`.")
    yield schema
    with engine.begin() as connection:
        connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    engine.dispose()


@pytest.fixture
async def engine(db_schema: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(
        _database_url(),
        poolclass=NullPool,
        connect_args={"prepare_threshold": None, "options": f"-csearch_path={db_schema}"},
    )
    tables = ", ".join(f'"{table.name}"' for table in Base.metadata.sorted_tables)
    async with engine.begin() as connection:
        await connection.execute(text(f"TRUNCATE {tables} CASCADE"))
    yield engine
    await engine.dispose()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def promokit() -> FakePromoKit:
    return FakePromoKit()


@pytest.fixture
def host() -> FakeHost:
    return FakeHost()


@pytest.fixture
def settings() -> Settings:
    return Settings(  # type: ignore[call-arg]
        _env_file=None,
        environment="test",
        database_url=_database_url(),
        credentials_encryption_keys=ENCRYPTION_KEY,
        promokit_base_url=fake_promokit.BASE_URL,
        promokit_api_key=fake_promokit.API_KEY,
    )


@pytest.fixture
def transport(promokit: FakePromoKit, host: FakeHost) -> httpx.MockTransport:
    """Routes outbound HTTP to the fakes; any other destination fails the test."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "promokit.test":
            return promokit.handle(request)
        if request.url.host == "host.test":
            return host.handle(request)
        raise AssertionError(f"unexpected outbound request to {request.url}")

    return httpx.MockTransport(handler)


@pytest.fixture
async def rt(
    engine: AsyncEngine, settings: Settings, clock: FakeClock, transport: httpx.MockTransport
) -> AsyncIterator[Runtime]:
    http = httpx.AsyncClient(transport=transport)
    yield Runtime(
        settings=settings,
        clock=clock,
        sessionmaker=async_sessionmaker(engine, expire_on_commit=False),
        http=http,
    )
    await http.aclose()


@pytest.fixture
async def client(rt: Runtime) -> AsyncIterator[httpx.AsyncClient]:
    """An HTTP client on the app, in-process."""
    from promotor.api.app import create_app

    app = create_app(rt)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield client


@pytest.fixture
async def org(rt: Runtime, host: FakeHost) -> Org:
    org = await make_org(rt)
    host.secret = org.host_secret
    return org


EVENT: dict[str, Any] = {
    "host_event_ref": "evt-1001",
    "title": "Midsummer Jazz Night",
    "description": "An evening of jazz in the courtyard.",
    "imageUrl": "https://host.test/images/jazz.jpg",
    "category": "music",
    "eventDate": "2026-12-01T19:30:00+01:00",
    "venue": "The Courtyard",
    "price": "€12",
    "ticketUrl": "https://host.test/tickets/evt-1001",
}


@pytest.fixture
def event() -> dict[str, Any]:
    return dict(EVENT)


@pytest.fixture
async def campaign(client: httpx.AsyncClient, org: Org, event: dict[str, Any]) -> dict[str, Any]:
    """A campaign created through the API, as the response describes it."""
    response = await client.post(
        "/v1/campaigns",
        json={"event": event, "email_list_id": "aud_123"},
        headers=org.headers,
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


SignedPost = Callable[..., Any]


@pytest.fixture
def signed_post(client: httpx.AsyncClient, rt: Runtime, org: Org) -> SignedPost:
    """POST a host webhook, signed with the organisation's inbound secret."""

    async def post(path: str, body: dict[str, Any], *, secret: str | None = None) -> httpx.Response:
        raw = json.dumps(body).encode()
        signature = auth.sign(secret or org.inbound_secret, raw, rt.clock.now())
        return await client.post(
            path,
            content=raw,
            headers={
                "Authorization": f"Bearer {org.api_key}",
                "Content-Type": "application/json",
                auth.SIGNATURE_HEADER: signature,
            },
        )

    return post
