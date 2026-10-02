"""The dependencies every service, route and worker task receives. Frozen.

A `Runtime` is built once per process (api or worker) and passed explicitly — there is no global
state, so tests build one with a fake clock, a fake HTTP transport and fake channels.

Conventions later phases build on:

- A service function is `async def fn(rt: Runtime, session: AsyncSession, ...)`. It flushes but
  never commits; the caller owns the transaction (`db/session.py`).
- A periodic task is `async def task(rt: Runtime, now: datetime) -> None` and opens its own
  sessions from `rt.sessionmaker` (`worker.py`).
- Every outbound HTTP call goes through `rt.http`, so tests fake it with `httpx.MockTransport`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import httpx

from promotor.clock import Clock, SystemClock
from promotor.config import Settings, get_settings
from promotor.db.session import SessionFactory, create_engine, create_sessionmaker
from promotor.schemas.enums import ChannelName

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

    from promotor.agent.model import AgentModel
    from promotor.channels.base import ChannelAdapter
    from promotor.hosting.store import AssetStore


@dataclass
class Runtime:
    settings: Settings
    clock: Clock
    sessionmaker: SessionFactory
    http: httpx.AsyncClient
    engine: AsyncEngine | None = None
    # Adapter instances, created on first use by `channels.registry.get_adapter`. Tests may
    # pre-populate this to substitute an adapter.
    adapters: dict[ChannelName, ChannelAdapter] = field(default_factory=dict)
    # Injected by tests; otherwise built on first use from `settings`.
    asset_store_override: AssetStore | None = None
    agent_model_override: AgentModel | None = None

    @property
    def asset_store(self) -> AssetStore:
        if self.asset_store_override is None:
            from promotor.hosting.store import build_asset_store

            self.asset_store_override = build_asset_store(self.settings)
        return self.asset_store_override

    @property
    def agent_model(self) -> AgentModel:
        if self.agent_model_override is None:
            from promotor.agent.model import build_agent_model

            self.agent_model_override = build_agent_model(self.settings)
        return self.agent_model_override

    async def aclose(self) -> None:
        await self.http.aclose()
        if self.engine is not None:
            await self.engine.dispose()


def build_runtime(settings: Settings | None = None, *, clock: Clock | None = None) -> Runtime:
    """The production runtime: system clock, a real HTTP client and a pooled engine."""
    settings = settings or get_settings()
    engine = create_engine(settings)
    return Runtime(
        settings=settings,
        clock=clock or SystemClock(),
        sessionmaker=create_sessionmaker(engine),
        http=httpx.AsyncClient(timeout=httpx.Timeout(30.0)),
        engine=engine,
    )
