"""A scripted fake of the agent's model (architecture §14.3, §17). No real model is called.

The script is a list of steps, one per `respond` call. A step is:

- a list of `(tool name, arguments)` pairs — the model asks for those tools;
- a callable taking the tool results so far and returning such a list (or a string), for a step
  that depends on an earlier result, such as a `candidate_id`;
- a string — the model answers with that text and asks for no tool, which ends the run;
- an exception — `respond` raises it.

When the script runs out, the model answers "Done." The fake records every request it was given,
so a test can read what the runner sent: the system prompt, the tools and the tool results.
"""

import asyncio
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from promotor.agent.model import ModelTurn, ToolCall, ToolSpec

Calls = Sequence[tuple[str, Mapping[str, Any]]]
Step = Calls | str | BaseException | Callable[[list[dict[str, Any]]], Any]


@dataclass
class Request:
    system: str
    messages: list[Mapping[str, Any]]
    tools: list[ToolSpec]
    max_tokens: int


@dataclass
class FakeAgentModel:
    script: list[Step] = field(default_factory=list)
    # Tokens each response reports, so a test can exhaust the budget.
    input_tokens: int = 100
    output_tokens: int = 20
    # Never answer: the run must be stopped by its time limit.
    hang: bool = False
    requests: list[Request] = field(default_factory=list)
    # Set when `respond` is first entered: a test waits on it instead of sleeping.
    called: asyncio.Event = field(default_factory=asyncio.Event)
    _calls: int = 0

    async def respond(
        self,
        *,
        system: str,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[ToolSpec],
        max_tokens: int,
    ) -> ModelTurn:
        self.requests.append(Request(system, list(messages), list(tools), max_tokens))
        self.called.set()
        if self.hang:
            await asyncio.Event().wait()
        step: Any = self.script.pop(0) if self.script else "Done."
        if callable(step):
            step = step(self.tool_results())
        if isinstance(step, BaseException):
            raise step
        if isinstance(step, str):
            return ModelTurn(step, (), self.input_tokens, self.output_tokens)
        calls = []
        for name, arguments in step:
            self._calls += 1
            calls.append(ToolCall(id=f"call-{self._calls}", name=name, input=dict(arguments)))
        return ModelTurn("", tuple(calls), self.input_tokens, self.output_tokens)

    def tool_results(self) -> list[dict[str, Any]]:
        """Every tool result the runner has sent back so far, decoded, in order."""
        if not self.requests:
            return []
        results = []
        for message in self.requests[-1].messages:
            content = message["content"]
            if message["role"] != "user" or isinstance(content, str):
                continue
            results.extend(
                json.loads(block["content"]) for block in content if block["type"] == "tool_result"
            )
        return results

    def result_of(self, tool: str) -> dict[str, Any]:
        """The latest result of a call to `tool`."""
        last = self.requests[-1].messages
        names: dict[str, str] = {}
        for message in last:
            if message["role"] == "assistant":
                names.update(
                    {b["id"]: b["name"] for b in message["content"] if b["type"] == "tool_use"}
                )
        found = None
        for message in last:
            content = message["content"]
            if message["role"] != "user" or isinstance(content, str):
                continue
            for block in content:
                if block["type"] == "tool_result" and names.get(block["tool_use_id"]) == tool:
                    found = json.loads(block["content"])
        assert found is not None, f"no result of {tool} was sent back to the model"
        result: dict[str, Any] = found
        return result
