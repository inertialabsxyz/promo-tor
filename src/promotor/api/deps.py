"""FastAPI dependencies: the runtime, a session per request, auth (architecture §7). Frozen."""

import uuid
from collections.abc import AsyncIterator
from typing import Annotated

import structlog
from fastapi import Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from promotor import auth
from promotor.api.errors import ValidationFailed
from promotor.auth import Actor, Principal
from promotor.db.session import session_scope
from promotor.runtime import Runtime
from promotor.schemas.enums import ActorType


def get_runtime(request: Request) -> Runtime:
    runtime: Runtime = request.app.state.runtime
    return runtime


RuntimeDep = Annotated[Runtime, Depends(get_runtime)]


async def get_session(rt: RuntimeDep) -> AsyncIterator[AsyncSession]:
    """One transaction per request: committed if the handler returns, rolled back if it raises.

    The dependency is function-scoped, so the commit happens before the response is sent: a
    caller never sees a success for a change that was not stored.
    """
    async with session_scope(rt.sessionmaker) as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(get_session, scope="function")]


async def get_principal(
    session: SessionDep,
    authorization: Annotated[str | None, Header()] = None,
    x_actor: Annotated[str | None, Header()] = None,
) -> Principal:
    """Authenticate the API key and read the acting staff member from `X-Actor`."""
    api_key = await auth.authenticate(session, authorization)
    actor_ref = x_actor.strip() if x_actor and x_actor.strip() else None
    if actor_ref is not None and len(actor_ref) > auth.MAX_ACTOR_LENGTH:
        raise ValidationFailed(details=f"X-Actor is longer than {auth.MAX_ACTOR_LENGTH} characters")
    structlog.contextvars.bind_contextvars(organisation_id=str(api_key.organisation_id))
    return Principal(
        organisation_id=api_key.organisation_id, api_key_id=api_key.id, actor_ref=actor_ref
    )


PrincipalDep = Annotated[Principal, Depends(get_principal)]


async def get_staff_actor(principal: PrincipalDep) -> Actor:
    """The acting staff member, for calls that must name one (an approval records its approver)."""
    if principal.actor_ref is None:
        raise ValidationFailed("missing_actor", "this call must carry an X-Actor header")
    return Actor(ActorType.STAFF, principal.actor_ref)


StaffActorDep = Annotated[Actor, Depends(get_staff_actor)]


async def get_signed_host(
    request: Request,
    rt: RuntimeDep,
    session: SessionDep,
    principal: PrincipalDep,
    x_promotor_signature: Annotated[str | None, Header()] = None,
) -> uuid.UUID:
    """Verify an inbound host webhook: the API key names the organisation, and the signature
    over the raw body must match that organisation's inbound secret (NFR-3). Returns the
    organisation ID."""
    await auth.verify_inbound_webhook(
        session,
        rt.settings,
        principal.organisation_id,
        await request.body(),
        x_promotor_signature,
        rt.clock.now(),
    )
    return principal.organisation_id


SignedHostDep = Annotated[uuid.UUID, Depends(get_signed_host)]
