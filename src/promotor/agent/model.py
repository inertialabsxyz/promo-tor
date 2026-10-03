"""The agent's LLM, behind a protocol (architecture §14.3; D9, D10). Owner: Phase A.7.

`AnthropicAgentModel` is the production implementation; tests use a scripted fake. Nothing in
`make check` calls a real model.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from anthropic import AsyncAnthropic

from promotor.config import Settings

# The SDK retries a rate limit, a timeout and a `5xx` this many times within one `respond`.
MAX_RETRIES = 2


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
    # Why the provider stopped, in its own words (`end_turn`, `tool_use`, `max_tokens` …).
    stop_reason: str | None = None


class AgentModel(Protocol):
    async def respond(
        self,
        *,
        system: str,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[ToolSpec],
        max_tokens: int,
    ) -> ModelTurn: ...


class AgentModelError(RuntimeError):
    """The model cannot be called, or it declined to answer. The run ends with `error`."""


class AnthropicAgentModel:
    """`AgentModel` over the Anthropic API; the model name is `Settings.agent_model`.

    `model` and `temperature` are for the evals, which pin each candidate model by ID and fix a
    low temperature where the model accepts one (architecture §14.5). In production neither is
    given: thinking and sampling are left at the model's defaults.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        model: str | None = None,
        temperature: float | None = None,
        client: AsyncAnthropic | None = None,
    ) -> None:
        self.settings = settings
        self.model = model or settings.agent_model
        self.temperature = temperature
        if client is None:
            if settings.anthropic_api_key is None:
                raise AgentModelError("PROMOTOR_ANTHROPIC_API_KEY is not set")
            client = AsyncAnthropic(
                api_key=settings.anthropic_api_key.get_secret_value(),
                timeout=float(settings.agent_run_timeout_seconds),
                max_retries=MAX_RETRIES,
            )
        self._client = client

    async def respond(
        self,
        *,
        system: str,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[ToolSpec],
        max_tokens: int,
    ) -> ModelTurn:
        response = await self._client.messages.create(
            model=self.model,
            max_tokens=max_tokens,
            system=system,
            messages=[dict(message) for message in messages],  # type: ignore[misc]  # the runner builds provider-shaped messages; the SDK's TypedDicts cannot be checked from a Mapping
            tools=[
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": dict(tool.input_schema),
                }
                for tool in tools
            ],
            # The SDK has no `temperature` argument: current Opus and Sonnet models refuse one.
            extra_body={"temperature": self.temperature} if self.temperature is not None else None,
        )
        if response.stop_reason == "refusal":
            raise AgentModelError("the model declined the request")
        usage = response.usage
        return ModelTurn(
            text="".join(block.text for block in response.content if block.type == "text"),
            tool_calls=tuple(
                ToolCall(id=block.id, name=block.name, input=dict(block.input))
                for block in response.content
                if block.type == "tool_use"
            ),
            # Cached input is input too: it counts against the run's token budget.
            input_tokens=usage.input_tokens
            + (usage.cache_creation_input_tokens or 0)
            + (usage.cache_read_input_tokens or 0),
            output_tokens=usage.output_tokens,
            # Thinking blocks included: the API needs them back unchanged on the next request.
            raw_content=tuple(block.to_dict() for block in response.content),
            stop_reason=response.stop_reason,
        )


def build_agent_model(settings: Settings) -> AgentModel:
    """The agent model configured in `settings`. Called once per runtime (`runtime.py`)."""
    return AnthropicAgentModel(settings)
