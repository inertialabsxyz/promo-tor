"""`AnthropicAgentModel`, against a client that returns recorded SDK messages. No network."""

from typing import Any

import pytest
from anthropic.types import Message
from tests.fakes.agent_model import FakeAgentModel

from promotor.agent.model import (
    AgentModel,
    AgentModelError,
    AnthropicAgentModel,
    ModelTurn,
    ToolSpec,
    build_agent_model,
)
from promotor.config import Settings

API_KEY = "sk-ant-test-0123456789abcdef"  # made up
TOOLS = [ToolSpec("get_campaign", "Read the campaign.", {"type": "object", "properties": {}})]


def _message(content: list[dict[str, Any]], stop_reason: str, **usage: int) -> Message:
    return Message.model_validate(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 5, **usage},
        }
    )


class _Messages:
    def __init__(self, response: Message) -> None:
        self.response = response
        self.requests: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Message:
        self.requests.append(kwargs)
        return self.response


class _Client:
    def __init__(self, response: Message) -> None:
        self.messages = _Messages(response)


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, anthropic_api_key=API_KEY, **overrides)  # type: ignore[call-arg]


def _model(response: Message, **kwargs: Any) -> tuple[AnthropicAgentModel, _Messages]:
    client = _Client(response)
    model = AnthropicAgentModel(_settings(), client=client, **kwargs)  # type: ignore[arg-type]
    return model, client.messages


async def _respond(model: AgentModel) -> ModelTurn:
    return await model.respond(
        system="You are the campaign agent.",
        messages=[{"role": "user", "content": "Review the campaign."}],
        tools=TOOLS,
        max_tokens=1000,
    )


async def test_a_tool_use_response_becomes_tool_calls_and_keeps_the_raw_blocks() -> None:
    content = [
        {"type": "thinking", "thinking": "", "signature": "sig-1"},
        {"type": "text", "text": "I will read the campaign."},
        {"type": "tool_use", "id": "toolu_1", "name": "get_campaign", "input": {}},
        {"type": "tool_use", "id": "toolu_2", "name": "get_sales_pace", "input": {"a": 1}},
    ]
    model, messages = _model(
        _message(content, "tool_use", cache_read_input_tokens=30, cache_creation_input_tokens=2)
    )
    turn = await _respond(model)

    assert turn.text == "I will read the campaign."
    assert [(call.id, call.name, call.input) for call in turn.tool_calls] == [
        ("toolu_1", "get_campaign", {}),
        ("toolu_2", "get_sales_pace", {"a": 1}),
    ]
    # Cached input counts against the budget too.
    assert (turn.input_tokens, turn.output_tokens) == (42, 5)
    assert turn.stop_reason == "tool_use"
    # The thinking block goes back unchanged on the next request.
    assert list(turn.raw_content) == content

    [request] = messages.requests
    assert request["model"] == "claude-opus-5-5"
    assert request["max_tokens"] == 1000
    assert request["system"] == "You are the campaign agent."
    assert request["messages"] == [{"role": "user", "content": "Review the campaign."}]
    assert request["tools"] == [
        {
            "name": "get_campaign",
            "description": "Read the campaign.",
            "input_schema": {"type": "object", "properties": {}},
        }
    ]
    # No sampling or thinking setting is sent: current Opus and Sonnet models refuse them.
    assert request["extra_body"] is None
    assert "temperature" not in request and "thinking" not in request
    assert "tool_choice" not in request


async def test_a_final_answer_has_no_tool_calls() -> None:
    model, _ = _model(_message([{"type": "text", "text": "No proposal is needed."}], "end_turn"))
    turn = await _respond(model)
    assert (turn.text, turn.tool_calls, turn.stop_reason) == (
        "No proposal is needed.",
        (),
        "end_turn",
    )


async def test_the_model_name_comes_from_settings_unless_an_eval_pins_one() -> None:
    answer = _message([{"type": "text", "text": "ok"}], "end_turn")
    client = _Client(answer)
    configured = AnthropicAgentModel(_settings(agent_model="claude-sonnet-5-5"), client=client)  # type: ignore[arg-type]
    await _respond(configured)
    assert client.messages.requests[0]["model"] == "claude-sonnet-5-5"

    pinned, messages = _model(answer, model="claude-haiku-4-5-20251001", temperature=0.0)
    await _respond(pinned)
    assert messages.requests[0]["model"] == "claude-haiku-4-5-20251001"
    assert messages.requests[0]["extra_body"] == {"temperature": 0.0}


async def test_a_refusal_is_an_error_not_an_answer() -> None:
    model, _ = _model(_message([], "refusal"))
    with pytest.raises(AgentModelError):
        await _respond(model)


def test_the_real_model_cannot_be_built_without_a_key() -> None:
    with pytest.raises(AgentModelError, match="PROMOTOR_ANTHROPIC_API_KEY"):
        build_agent_model(Settings(_env_file=None, anthropic_api_key=None))  # type: ignore[call-arg]
    built = build_agent_model(_settings())
    assert isinstance(built, AnthropicAgentModel)
    assert built.model == "claude-opus-5-5"
    # The key is held by the SDK client, not echoed by the model object.
    assert API_KEY not in repr(built.__dict__["settings"])


async def test_the_scripted_fake_follows_its_script() -> None:
    fake = FakeAgentModel(script=[[("get_campaign", {})], "Done here."])
    first = await _respond(fake)
    assert [(call.id, call.name) for call in first.tool_calls] == [("call-1", "get_campaign")]
    second = await _respond(fake)
    assert (second.text, second.tool_calls) == ("Done here.", ())
    assert (await _respond(fake)).text == "Done."
    assert len(fake.requests) == 3
