"""The agent's LLM, behind a protocol (architecture §14.3; D9, D10). Owner: Phase A.7.

`AnthropicAgentModel` is the production implementation; tests use a scripted fake. Nothing in
`make check` calls a real model.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from promotor.config import Settings


@dataclass(frozen=True)
class ToolSpec:
    """One tool offered to the model: a name, a description and a JSON schema for its input."""

    name: str
    description: str
    input_schema: Mapping[str, Any]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    input: Mapping[str, Any]


@dataclass(frozen=True)
class ModelTurn:
    """One response from the model: text, the tools it wants called, and what it cost."""

    text: str
    tool_calls: Sequence[ToolCall] = field(default_factory=tuple)
    input_tokens: int = 0
    output_tokens: int = 0
    # The provider's content blocks for this turn, replayed verbatim on the next request.
    raw_content: Sequence[Mapping[str, Any]] = field(default_factory=tuple)


class AgentModel(Protocol):
    async def respond(
        self,
        *,
        system: str,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[ToolSpec],
        max_tokens: int,
    ) -> ModelTurn: ...


class AnthropicAgentModel:
    """`AgentModel` over the Anthropic API; the model name is `Settings.agent_model`."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    # Phase A.7 stub — owner implements
    async def respond(
        self,
        *,
        system: str,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[ToolSpec],
        max_tokens: int,
    ) -> ModelTurn:
        raise NotImplementedError("Phase A.7")


# Phase A.7 stub — owner implements
def build_agent_model(settings: Settings) -> AgentModel:
    """The agent model configured in `settings`. Called once per runtime (`runtime.py`)."""
    raise NotImplementedError("Phase A.7")
