from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from typing import Any

import pytest

from ouro import __version__
from ouro.config import get_provider_template
from ouro.kernel.content import ImageContent, TextContent
from ouro.kernel.reasoning import ReasoningCapability, ReasoningRequest
from ouro.providers import AnthropicMessagesProvider
from ouro.providers.anthropic_messages.codec import (
    content_blocks_from_response,
    messages_to_anthropic_messages,
)
from ouro.providers.http_provider import HTTPConnection
from ouro.providers.reasoning import ReasoningPayloadEncoder
from ouro.serialization.messages import (
    ModelMessage,
    ProviderContinuationArtifact,
    ToolCallRequest,
    ToolResultReference,
)
from ouro.serialization.provider import ModelMetadata, Usage


class FakeTransport:
    def __init__(self, response: dict[str, Any]) -> None:
        self.response = response
        self.requests: list[dict[str, Any]] = []

    async def post_json(
        self,
        *,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
    ) -> dict[str, Any]:
        self.requests.append(
            {
                "url": url,
                "headers": dict(headers),
                "payload": dict(payload),
                "timeout": timeout,
            }
        )
        return self.response


def test_complete_tool_blocks_distinguish_missing_input_from_json_values():
    _, _, calls = content_blocks_from_response(
        {
            "content": [
                {"type": "tool_use", "id": str(i), "name": "Act", **fields}
                for i, fields in enumerate([{}, {"input": None}, {"input": {}}])
            ]
        }
    )
    assert [call.arguments_delta for call in calls] == [None, "null", "{}"]


def test_native_replay_requires_complete_response_content():
    message = ModelMessage.text(role="assistant", text="answer")
    message.provider_continuation = ProviderContinuationArtifact(
        provider_id="test",
        protocol="anthropic-messages",
        model_id="test",
        blocks=({"type": "thinking", "thinking": "partial", "signature": "sig"},),
    )
    with pytest.raises(ValueError, match="complete response content"):
        messages_to_anthropic_messages(
            [message],
            system_prompt="",
            supports_image_input=False,
            provider_id="test",
            model_id="test",
        )


def test_legacy_tool_continuation_replays_committed_arguments_and_signed_content():
    thinking = {"type": "thinking", "thinking": "check", "signature": "sig"}
    old_call = {"type": "tool_use", "id": "old", "name": "Read", "input": []}
    dropped = {"type": "tool_use", "id": "", "name": "Read", "input": {}}
    message = ModelMessage(
        role="assistant",
        tool_calls=[ToolCallRequest(id="old", name="Read", arguments={})],
        provider_continuation=ProviderContinuationArtifact(
            provider_id="test",
            protocol="anthropic-messages",
            model_id="test",
            blocks=({"content": [thinking, dropped, old_call]},),
        ),
    )
    _, dialogue = messages_to_anthropic_messages(
        [message],
        system_prompt="",
        supports_image_input=False,
        provider_id="test",
        model_id="test",
    )
    assert dialogue == [{"role": "assistant", "content": [thinking, {**old_call, "input": {}}]}]
    assert message.provider_continuation.blocks[0]["content"] == [thinking, dropped, old_call]


class FakeStreamingTransport(FakeTransport):
    def __init__(self, chunks: list[dict[str, Any]]) -> None:
        super().__init__({})
        self.chunks = chunks

    async def stream_json(
        self,
        *,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
    ) -> AsyncIterator[Mapping[str, Any]]:
        self.requests.append(
            {
                "url": url,
                "headers": dict(headers),
                "payload": dict(payload),
                "timeout": timeout,
            }
        )
        for chunk in self.chunks:
            yield chunk


async def test_messages_tool_support_stays_fixed_while_consuming_a_stream() -> None:
    transport = FakeStreamingTransport(
        [
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "hello"},
            },
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "tool_use", "id": "call_1", "name": "Read", "input": {}},
            },
        ]
    )
    provider = AnthropicMessagesProvider(
        HTTPConnection(base_url="https://example.test"), transport=transport
    )
    model = ModelMetadata(
        model_id="test", provider_id="test", max_output_tokens=64, supports_tools=False
    )
    events = provider.stream(model=model, messages=[])
    assert (await anext(events)).text == "hello"
    model.supports_tools = True
    remaining = [event async for event in events]
    assert [event.type for event in remaining] == ["error"]
    assert "without tool support" in (remaining[0].error or "")


async def test_messages_requires_output_limit_before_transport() -> None:
    transport = FakeTransport({})
    provider = AnthropicMessagesProvider(
        HTTPConnection(base_url="https://example.test"), transport=transport
    )
    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(model_id="test", provider_id="test"), messages=[]
        )
    ]
    assert len(events) == 1
    assert events[0].type == "error"
    assert events[0].error is not None
    assert "requires an explicit max_output_tokens" in events[0].error
    assert transport.requests == []


@pytest.mark.parametrize(
    "arguments",
    [
        "",
        '{"text":"line\nbreak"}',
    ],
    ids=["empty", "invalid-json"],
)
async def test_invalid_tool_json_reaches_core_with_completion_and_usage(arguments: str) -> None:
    transport = FakeStreamingTransport(
        [
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "tool_use",
                    "id": "bad",
                    "name": "Write",
                    "input": {},
                },
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": arguments,
                },
            },
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 7},
            },
            {"type": "message_stop"},
        ]
    )
    provider = AnthropicMessagesProvider(
        HTTPConnection(base_url="https://example.test"), transport=transport
    )
    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(model_id="test", provider_id="test", max_output_tokens=100),
            messages=[],
        )
    ]
    assert not any(event.type == "error" for event in events)
    if arguments:
        assert not any(event.type == "continuation" for event in events)
    assert events[-1].type == "done"
    assert events[-1].usage is not None and events[-1].completion is not None
    assert events[-1].usage.output_tokens == 7
    assert events[-1].completion.finish_reason == "tool_call"
    assert [event.tool_call_delta.arguments_delta for event in events if event.tool_call_delta] == [
        None,
        arguments,
    ]


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    ("reason", "normalized_reason", "thinking"),
    [
        ("end_turn", "stop", False),
        ("max_tokens", "length", False),
        ("refusal", "content_filter", False),
        ("end_turn", "stop", True),
    ],
)
async def test_anthropic_terminal_facts_survive_empty_or_hidden_output(
    streaming, reason, normalized_reason, thinking
) -> None:
    content = [{"type": "redacted_thinking", "data": "opaque"}] if thinking else []
    transport = (
        FakeStreamingTransport(
            [
                {"type": "message_start", "message": {"usage": {"input_tokens": 2}}},
                *[{"type": "content_block_start", "index": 0, "content_block": b} for b in content],
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": reason},
                    "usage": {"output_tokens": 3},
                },
                {"type": "message_stop"},
            ]
        )
        if streaming
        else FakeTransport(
            {
                "type": "message",
                "content": content,
                "stop_reason": reason,
                "usage": {"input_tokens": 2, "output_tokens": 3},
            }
        )
    )
    provider = AnthropicMessagesProvider(
        HTTPConnection(base_url="https://example.test"), transport=transport
    )
    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(
                max_output_tokens=1024,
                model_id="test",
                provider_id="test",
                reasoning=ReasoningCapability(),
            ),
            messages=[],
        )
    ]
    assert [event.type for event in events] == (["continuation", "done"] if thinking else ["done"])
    if thinking:
        assert events[0].continuation is not None
        assert events[0].continuation.blocks == ({"content": content},)
    assert events[-1].completion is not None and events[-1].usage is not None
    assert events[-1].completion.finish_reason == normalized_reason
    assert events[-1].completion.provider_finish_reason == reason
    assert events[-1].completion.has_reasoning is thinking
    assert events[-1].usage.output_tokens == 3
    assert len(transport.requests) == 1


async def test_anthropic_empty_stream_without_terminal_is_an_interruption() -> None:
    provider = AnthropicMessagesProvider(
        HTTPConnection(base_url="https://example.test"), transport=FakeStreamingTransport([])
    )
    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(max_output_tokens=1024, model_id="test", provider_id="test"),
            messages=[],
        )
    ]
    assert [event.type for event in events] == ["error"]
    assert events[0].error == "provider stream ended without message_stop"


@pytest.mark.asyncio
async def test_anthropic_provider_maps_messages_tools_and_response_blocks() -> None:
    transport = FakeTransport(
        {
            "type": "message",
            "content": [
                {
                    "type": "thinking",
                    "thinking": "I should inspect the file.",
                    "signature": "sig_1",
                },
                {"type": "text", "text": "I'll read it."},
                {
                    "type": "tool_use",
                    "id": "call_2",
                    "name": "Read",
                    "input": {"path": "CHANGELOG.md"},
                },
            ],
            "usage": {
                "input_tokens": 12,
                "output_tokens": 7,
                "cache_read_input_tokens": 3,
                "cache_creation_input_tokens": 2,
            },
            "stop_reason": "tool_use",
        }
    )
    reasoning = get_provider_template("anthropic").endpoint().reasoning
    provider = AnthropicMessagesProvider(
        HTTPConnection(base_url="https://api.example.test"),
        api_key="secret",
        transport=transport,
        reasoning_encoder=ReasoningPayloadEncoder(reasoning.profile),
    )
    assistant = ModelMessage.text(role="assistant", text="I'll inspect it.").model_copy(
        update={
            "tool_calls": [
                ToolCallRequest(
                    id="call_1",
                    name="Read",
                    arguments={"path": "README.md"},
                )
            ]
        }
    )
    tool_result = ModelMessage.text(role="tool_result", text="contents").model_copy(
        update={
            "tool_result": ToolResultReference(
                tool_call_id="call_1",
                tool_name="Read",
            )
        }
    )
    user = ModelMessage(
        role="user",
        content=[
            TextContent(text="Read this image too."),
            ImageContent(uri="data:image/png;base64,abc", media_type="image/png"),
        ],
    )
    model = ModelMetadata(
        max_output_tokens=1024,
        model_id="claude-test",
        provider_id="anthropic",
        supports_streaming=False,
        supports_image_input=True,
        reasoning=reasoning.capability,
        reasoning_request=ReasoningRequest(mode="enabled", effort="low", summary="omitted"),
    )

    events = [
        event
        async for event in provider.stream(
            model=model,
            system_prompt="Be precise.",
            messages=[
                ModelMessage.text(
                    role="system",
                    text="Workspace policy.",
                    semantic_tag="system-reminder",
                ),
                user,
                assistant,
                tool_result,
            ],
            tools=[
                {
                    "name": "Read",
                    "description": "Read a file.",
                    "parameters_schema": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                    },
                }
            ],
        )
    ]

    assert [event.type for event in events] == [
        "reasoning_delta",
        "text_delta",
        "tool_call_delta",
        "continuation",
        "done",
    ]
    assert events[2].tool_call_delta is not None
    assert events[2].tool_call_delta.arguments_delta == '{"path":"CHANGELOG.md"}'
    assert events[3].continuation is not None
    assert events[3].continuation.blocks == ({"content": transport.response["content"]},)
    assert events[-1].usage is not None
    assert events[-1].usage.input_tokens == 17
    assert events[-1].usage.cache_read_tokens == 3
    assert events[-1].usage.cache_write_tokens == 2
    assert events[-1].completion is not None
    assert events[-1].completion.finish_reason == "tool_call"
    assert events[-1].completion.provider_finish_reason == "tool_use"
    request = transport.requests[0]
    assert request["url"] == "https://api.example.test/v1/messages"
    assert request["payload"]["thinking"] == {"type": "adaptive", "display": "omitted"}
    assert request["payload"]["output_config"] == {"effort": "low"}
    assert request["headers"] == {
        "user-agent": f"ouro/{__version__}",
        "anthropic-version": "2023-06-01",
        "x-api-key": "secret",
    }
    assert request["payload"]["system"] == (
        "Be precise.\n\n<system-reminder>\nWorkspace policy.\n</system-reminder>"
    )
    assert request["payload"]["output_config"] == {"effort": "low"}
    assert request["payload"]["messages"][0]["content"][1] == {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/png",
            "data": "abc",
        },
    }
    assert request["payload"]["messages"][1]["content"][1] == {
        "type": "tool_use",
        "id": "call_1",
        "name": "Read",
        "input": {"path": "README.md"},
    }
    assert request["payload"]["messages"][2]["content"][0]["type"] == "tool_result"
    assert request["payload"]["tools"][0]["input_schema"]["type"] == "object"


@pytest.mark.asyncio
async def test_anthropic_provider_streams_text_tool_deltas_and_usage() -> None:
    transport = FakeStreamingTransport(
        [
            {
                "type": "message_start",
                "message": {
                    "usage": {
                        "input_tokens": 5,
                        "output_tokens": 0,
                        "cache_read_input_tokens": 3,
                        "cache_creation_input_tokens": 2,
                    }
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "hello"},
            },
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {
                    "type": "tool_use",
                    "id": "call_1",
                    "name": "Read",
                    "input": {},
                },
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": '{"path":"README.md"}',
                },
            },
            {
                "type": "content_block_start",
                "index": 2,
                "content_block": {
                    "type": "tool_use",
                    "id": "call_2",
                    "name": "Bash",
                    "input": {},
                },
            },
            {
                "type": "content_block_delta",
                "index": 2,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": '{"command":"pw',
                },
            },
            {
                "type": "message_delta",
                "delta": {"stop_reason": "max_tokens"},
                "usage": {"output_tokens": 4},
            },
            {"type": "message_stop"},
        ]
    )
    provider = AnthropicMessagesProvider(
        HTTPConnection(base_url="https://api.example.test"), transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(
                max_output_tokens=1024,
                model_id="claude-test",
                provider_id="anthropic",
                reasoning=ReasoningCapability(),
            ),
            messages=[ModelMessage.text(role="user", text="hello")],
        )
    ]

    assert [event.type for event in events] == [
        "text_delta",
        "tool_call_delta",
        "tool_call_delta",
        "tool_call_delta",
        "tool_call_delta",
        "done",
    ]
    deltas = [event.tool_call_delta for event in events if event.tool_call_delta is not None]
    assert [delta.index for delta in deltas] == [0, 0, 1, 1]
    assert deltas[0].id_delta == "call_1"
    assert deltas[1].arguments_delta == '{"path":"README.md"}'
    assert deltas[2].id_delta == "call_2"
    assert deltas[3].arguments_delta == '{"command":"pw'
    assert events[-1].usage is not None
    assert events[-1].usage.input_tokens == 10
    assert events[-1].usage.output_tokens == 4
    assert events[-1].usage.cache_read_tokens == 3
    assert events[-1].usage.cache_write_tokens == 2
    assert events[-1].completion is not None
    assert events[-1].completion.finish_reason == "length"


@pytest.mark.parametrize(
    ("delta_usage", "expected_usage"),
    [
        pytest.param(
            {"cache_read_input_tokens": 4, "output_tokens": 3},
            Usage(input_tokens=11, output_tokens=3, cache_read_tokens=4, cache_write_tokens=2),
            id="late-cache-read",
        ),
        pytest.param(
            {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0},
            Usage(input_tokens=2, cache_write_tokens=2),
            id="explicit-zero-updates-counts",
        ),
        pytest.param(
            {"input_tokens": 8, "output_tokens": 3, "cache_read_input_tokens": None},
            Usage(input_tokens=13, output_tokens=3, cache_read_tokens=3, cache_write_tokens=2),
            id="null-leaves-cache-read-count-in-place",
        ),
    ],
)
async def test_anthropic_stream_merges_reported_counters_before_computing_total(
    delta_usage: dict[str, Any], expected_usage: Usage
) -> None:
    transport = FakeStreamingTransport(
        [
            {
                "type": "message_start",
                "message": {
                    "usage": {
                        "input_tokens": 5,
                        "output_tokens": 1,
                        "cache_read_input_tokens": 3,
                        "cache_creation_input_tokens": 2,
                    }
                },
            },
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": delta_usage},
            {"type": "message_stop"},
        ]
    )
    provider = AnthropicMessagesProvider(
        HTTPConnection(base_url="https://example.test"), transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(model_id="test", provider_id="test", max_output_tokens=32),
            messages=[],
        )
    ]

    assert [event.type for event in events] == ["done"]
    assert events[-1].usage == expected_usage


@pytest.mark.parametrize("streaming", [False, True], ids=["json", "sse"])
async def test_anthropic_leaves_unreported_usage_unknown(streaming: bool) -> None:
    transport = (
        FakeStreamingTransport(
            [
                {"type": "message_start", "message": {"content": []}},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": None},
                {"type": "message_stop"},
            ]
        )
        if streaming
        else FakeTransport(
            {"content": [{"type": "text", "text": "hello"}], "stop_reason": "end_turn"}
        )
    )
    provider = AnthropicMessagesProvider(
        HTTPConnection(base_url="https://example.test"), transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(
                model_id="test",
                provider_id="test",
                max_output_tokens=32,
                supports_streaming=streaming,
            ),
            messages=[],
        )
    ]

    assert events[-1].type == "done"
    assert events[-1].usage is None


@pytest.mark.asyncio
async def test_anthropic_stream_rejects_tool_input_without_a_started_tool_block() -> None:
    transport = FakeStreamingTransport(
        [
            {
                "type": "message_start",
                "message": {"usage": {"input_tokens": 1, "output_tokens": 0}},
            },
            {
                "type": "content_block_delta",
                "index": 3,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": '{"path":"README.md"}',
                },
            },
            {"type": "message_stop"},
        ]
    )
    provider = AnthropicMessagesProvider(
        HTTPConnection(base_url="https://api.example.test"), transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(
                max_output_tokens=1024, model_id="claude-test", provider_id="anthropic"
            ),
            messages=[ModelMessage.text(role="user", text="read")],
        )
    ]

    assert [event.type for event in events] == ["error"]
    assert events[0].error == ("provider streamed tool input for an unknown content block index: 3")


@pytest.mark.asyncio
async def test_anthropic_stream_preserves_signed_thinking_for_same_route_only() -> None:
    transport = FakeStreamingTransport(
        [
            {"type": "message_start", "message": {"usage": {"input_tokens": 2}}},
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": "", "signature": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "ch"},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "eck"},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "sig"},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "check"},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "ing"},
            },
            {"type": "content_block_stop", "index": 1},
            {
                "type": "content_block_start",
                "index": 2,
                "content_block": {"type": "redacted_thinking", "data": "opaque"},
            },
            {"type": "content_block_stop", "index": 2},
            {
                "type": "content_block_start",
                "index": 3,
                "content_block": {
                    "type": "tool_use",
                    "id": "call_1",
                    "name": "Read",
                    "input": {},
                },
            },
            {
                "type": "content_block_delta",
                "index": 3,
                "delta": {"type": "input_json_delta", "partial_json": '{"path":"README.md"}'},
            },
            {"type": "content_block_stop", "index": 3},
            {"type": "message_stop"},
        ]
    )
    reasoning = get_provider_template("anthropic").endpoint("claude-opus-5-5").reasoning
    provider = AnthropicMessagesProvider(
        HTTPConnection(base_url="https://api.example.test", provider_id="anthropic"),
        transport=transport,
        reasoning_encoder=ReasoningPayloadEncoder(reasoning.profile),
    )
    model = ModelMetadata(
        max_output_tokens=1024,
        model_id="claude-opus-5-5",
        provider_id="anthropic",
        reasoning=reasoning.capability,
        reasoning_request=ReasoningRequest(mode="enabled", effort="high"),
    )

    events = [
        event
        async for event in provider.stream(
            model=model,
            messages=[ModelMessage.text(role="user", text="think")],
        )
    ]

    assert [event.type for event in events] == [
        "reasoning_delta",
        "reasoning_delta",
        "text_delta",
        "text_delta",
        "tool_call_delta",
        "tool_call_delta",
        "continuation",
        "done",
    ]
    continuation = events[-2].continuation
    assert continuation is not None
    native_content = [
        {"type": "thinking", "thinking": "check", "signature": "sig"},
        {"type": "text", "text": "checking"},
        {"type": "redacted_thinking", "data": "opaque"},
        {"type": "tool_use", "id": "call_1", "name": "Read", "input": {"path": "README.md"}},
    ]
    assert continuation.blocks == ({"content": native_content},)

    replay_transport = FakeTransport(
        {"type": "message", "content": [{"type": "text", "text": "ok"}]}
    )
    provider.transport = replay_transport
    matching = ModelMessage.text(role="assistant", text="checking").model_copy(
        update={
            "reasoning_content": "check",
            "provider_continuation": continuation,
            "tool_calls": [
                ToolCallRequest(id="call_1", name="Read", arguments={"path": "README.md"})
            ],
        }
    )
    mismatched = matching.model_copy(
        update={
            "provider_continuation": ProviderContinuationArtifact(
                provider_id="anthropic",
                protocol="anthropic-messages",
                model_id="other-model",
                blocks=continuation.blocks,
            )
        }
    )

    async for _ in provider.stream(model=model, messages=[matching]):
        pass
    async for _ in provider.stream(model=model, messages=[mismatched]):
        pass

    matching_content = replay_transport.requests[0]["payload"]["messages"][0]["content"]
    mismatched_content = replay_transport.requests[1]["payload"]["messages"][0]["content"]
    assert matching_content == native_content
    assert mismatched_content == [
        native_content[1],
        native_content[3],
    ]
    assert transport.requests[0]["payload"]["stream"] is True


@pytest.mark.asyncio
async def test_anthropic_provider_rejects_unsupported_image_without_request() -> None:
    transport = FakeTransport({})
    provider = AnthropicMessagesProvider(
        HTTPConnection(base_url="https://api.example.test"), transport=transport
    )
    message = ModelMessage(
        role="user",
        content=[ImageContent(uri="https://example.test/image.png")],
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(
                max_output_tokens=1024,
                model_id="claude-test",
                provider_id="anthropic",
                supports_image_input=False,
            ),
            messages=[message],
        )
    ]

    assert [event.type for event in events] == ["error"]
    assert events[0].error == "model endpoint does not support image input"
    assert transport.requests == []
