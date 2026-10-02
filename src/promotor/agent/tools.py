"""The agent's tools and their dispatcher (architecture §14.3; NFR-8). Owner: Phase A.7.

The dispatcher is the agent's entire capability surface (EV-11): read tools, `regenerate_content`
and `create_proposal`. There are no other tools.
"""

import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from promotor.agent.model import ToolSpec
from promotor.runtime import Runtime

READ_TOOLS: tuple[str, ...] = (
    "get_campaign",
    "get_schedule",
    "get_metrics",
    "get_sales_pace",
    "get_proposal_history",
)
WRITE_TOOLS: tuple[str, ...] = ("regenerate_content", "create_proposal")
TOOL_NAMES: tuple[str, ...] = READ_TOOLS + WRITE_TOOLS


# Phase A.7 stub — owner implements
def tool_specs() -> Sequence[ToolSpec]:
    """The specification of every tool in `TOOL_NAMES`, as offered to the model."""
    raise NotImplementedError("Phase A.7")


# Phase A.7 stub — owner implements
async def dispatch(
    rt: Runtime,
    session: AsyncSession,
    agent_run_id: uuid.UUID,
    name: str,
    arguments: Mapping[str, Any],
) -> Mapping[str, Any]:
    """Run one tool call for an agent run and return its JSON result. An unknown tool name is
    refused."""
    raise NotImplementedError("Phase A.7")
