"""The agent's prompt (architecture §14.3). Owner: Phase A.7."""

from promotor.db.models import AgentRun


# Phase A.7 stub — owner implements
def system_prompt() -> str:
    """The agent's standing instructions."""
    raise NotImplementedError("Phase A.7")


# Phase A.7 stub — owner implements
def run_prompt(agent_run: AgentRun) -> str:
    """The opening message of one run: which campaign, and why the run was triggered."""
    raise NotImplementedError("Phase A.7")
