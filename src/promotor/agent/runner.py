"""One agent run: a bounded tool-use loop (architecture §14.3; FR-16, NFR-8). Owner: Phase A.7."""

import uuid

from promotor.runtime import Runtime


# Phase A.7 stub — owner implements
async def run(rt: Runtime, agent_run_id: uuid.UUID) -> None:
    """Drive one run against `rt.agent_model` within the turn, token and wall-clock limits in
    `Settings`. Ends with status `ok`, `timeout`, `budget` or `error`; never raises into the
    worker (EV-14)."""
    raise NotImplementedError("Phase A.7")
