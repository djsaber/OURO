from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from typing import Any

import httpx
import pytest

from ouro.config import EndpointReasoningConfig, openai_chat_completions_effort_reasoning
from ouro.kernel.content import ImageContent, TextContent
from ouro.kernel.reasoning import ReasoningRequest
from ouro.kernel.request_context import ProviderRetryPolicy
from ouro.providers import OpenAIChatCompletionsProvider
from ouro.providers.http_provider import HTTPConnection
from ouro.providers.http_transport import (
    HttpxProviderHTTPTransport,
    ProviderTransportError,
)
from ouro.providers.reasoning import ReasoningPayloadEncoder
from ouro.serialization.messages import ModelMessage, ToolCallRequest, ToolResultReference
from ouro.serialization.provider import ModelMetadata, Usage

_OPENAI_REASONING = openai_chat_completions_effort_reasoning()


class FakeTransport:
    def __init__(self, response: dict[str, Any] | Exception) -> None:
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
                "headers": headers,
                "payload": payload,
                "timeout": timeout,
            }
        )
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


class FakeStreamingTransport:
    def __init__(self, chunks: list[dict[str, Any]]) -> None:
        self.chunks = chunks
        self.requests: list[dict[str, Any]] = []

    async def post_json(
        self,
        *,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout: float,
    ) -> dict[str, Any]:
        del url, headers, payload, timeout
        raise AssertionError("streaming transport should not use post_json")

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
                "headers": headers,
                "payload": payload,
                "timeout": timeout,
            }
        )
        for chunk in self.chunks:
            yield chunk


class SequencedTransport(FakeTransport):
    def __init__(self, responses: list[dict[str, Any] | Exception]) -> None:
        super().__init__({})
        self.responses = list(responses)

    async def post_json(self, **kwargs) -> dict[str, Any]:
        self.requests.append(dict(kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class PartialFailureStreamingTransport(FakeStreamingTransport):
    async def stream_json(self, **kwargs) -> AsyncIterator[Mapping[str, Any]]:
        self.requests.append(dict(kwargs))
        yield {"choices": [{"delta": {"content": "partial"}}]}
        raise ProviderTransportError("connection lost", retryable=True)


@pytest.mark.asyncio
async def test_httpx_transport_posts_json() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        transport = HttpxProviderHTTPTransport(client)
        result = await transport.post_json(
            url="https://example.test/v1/chat/completions",
            headers={"authorization": "Bearer secret"},
            payload={"model": "glm-test"},
            timeout=12,
        )

    assert result == {"ok": True}
    assert requests[0].headers["authorization"] == "Bearer secret"
    assert json.loads(requests[0].content) == {"model": "glm-test"}


@pytest.mark.asyncio
async def test_httpx_transport_streams_sse_json() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            text='data: {"choices":[{"delta":{"content":"he"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"llo"}}]}\n\n'
            "data: [DONE]\n\ndata: ignored after completion\n\n",
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        transport = HttpxProviderHTTPTransport(client)
        chunks = [
            chunk
            async for chunk in transport.stream_json(
                url="https://example.test/v1/chat/completions",
                headers={"authorization": "Bearer secret"},
                payload={"model": "glm-test", "stream": True},
                timeout=12,
            )
        ]

    assert [chunk["choices"][0]["delta"]["content"] for chunk in chunks] == ["he", "llo"]
    assert requests[0].headers["accept"] == "text/event-stream"
    assert json.loads(requests[0].content)["stream"] is True
    assert requests[0].extensions["timeout"] == {
        "connect": 12,
        "read": None,
        "write": 12,
        "pool": 12,
    }


@pytest.mark.parametrize(
    ("headers", "encoding"),
    [
        ({}, "utf-8"),
        ({"content-type": "text/plain"}, "utf-8"),
        ({"content-type": "text/event-stream"}, "utf-8"),
        ({"content-type": "text/event-stream; charset=utf-16"}, "utf-16"),
    ],
)
async def test_sse_preserves_unicode_and_final_event_across_chunk_boundaries(headers, encoding):
    text = "a\u2028b\u0085c\u2029d"

    async def body():
        # Fragment the code points, CRLF and field names across reads.
        wire = (
            ": heartbeat\r\nevent: message\r\n\r\nid: 1\r\nevent: ping\r\n\r\n"
            'data: {"text":\r\n'
            f'data: "{text}"}}\r\n\r\n'
            'data: {"last": true}'
        )
        for byte in wire.encode(encoding):
            yield bytes([byte])

    def respond(request):
        return httpx.Response(200, headers=headers, content=body())

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        stream = HttpxProviderHTTPTransport(client).stream_json(
            url="https://example.test", headers={}, payload={}, timeout=2
        )
        assert [chunk async for chunk in stream] == [{"text": text}, {"last": True}]


@pytest.mark.parametrize("wire", ["data:", "id: 1\n\ndata:", "data: {", "data: []"])
async def test_sse_rejects_invalid_final_payload_even_without_a_blank_line(wire):
    def respond(request):
        return httpx.Response(200, text=wire)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        stream = HttpxProviderHTTPTransport(client).stream_json(
            url="https://example.test", headers={}, payload={}, timeout=2
        )
        with pytest.raises(ProviderTransportError, match="stream chunk") as error:
            await anext(stream)
        assert not error.value.retryable


async def test_sse_connection_failure_does_not_publish_unterminated_event():
    async def body():
        yield b'data: {"incomplete":true}\n'
        raise httpx.ReadError("stream interrupted")

    def respond(request):
        return httpx.Response(200, content=body())

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        stream = HttpxProviderHTTPTransport(client).stream_json(
            url="https://example.test", headers={}, payload={}, timeout=2
        )
        with pytest.raises(ProviderTransportError, match="stream interrupted") as error:
            await anext(stream)
        assert error.value.retryable


@pytest.mark.asyncio
async def test_httpx_transport_reports_http_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(429, text="too many requests")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        transport = HttpxProviderHTTPTransport(client)
        with pytest.raises(RuntimeError, match="provider HTTP 429"):
            await transport.post_json(
                url="https://example.test/v1/chat/completions",
                headers={},
                payload={"model": "glm-test"},
                timeout=12,
            )


@pytest.mark.asyncio
async def test_httpx_transport_streaming_connection_drop_reports_error_type() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        raise httpx.ReadError("")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        transport = HttpxProviderHTTPTransport(client)
        with pytest.raises(
            ProviderTransportError, match=r"provider connection failed: ReadError$"
        ) as exc_info:
            async for _ in transport.stream_json(
                url="https://example.test/v1/chat/completions",
                headers={},
                payload={"model": "glm-test", "stream": True},
                timeout=12,
            ):
                pass

    assert exc_info.value.retryable is True


@pytest.mark.asyncio
async def test_httpx_transport_post_connection_drop_reports_error_type() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        raise httpx.ConnectError("")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        transport = HttpxProviderHTTPTransport(client)
        with pytest.raises(
            ProviderTransportError, match=r"provider connection failed: ConnectError$"
        ):
            await transport.post_json(
                url="https://example.test/v1/chat/completions",
                headers={},
                payload={"model": "glm-test"},
                timeout=12,
            )


@pytest.mark.asyncio
async def test_chat_completions_streams_text_response() -> None:
    transport = FakeTransport(
        {
            "choices": [
                {
                    "message": {"role": "assistant", "content": "hello"},
                    "finish_reason": "length",
                }
            ],
            "usage": {
                "prompt_tokens": 3,
                "completion_tokens": 2,
                "prompt_tokens_details": {"cached_tokens": 2},
            },
        }
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), api_key="secret", transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(model_id="glm-test", provider_id="glm"),
            messages=[
                ModelMessage.text(role="user", text="say hello"),
            ],
        )
    ]

    assert [event.type for event in events] == ["text_delta", "done"]
    assert events[0].text == "hello"
    assert events[-1].usage is not None
    assert events[-1].usage.input_tokens == 3
    assert events[-1].usage.output_tokens == 2
    assert events[-1].usage.cache_read_tokens == 2
    assert events[-1].completion is not None
    assert events[-1].completion.finish_reason == "length"
    assert events[-1].completion.provider_finish_reason == "length"
    assert transport.requests[0]["url"] == "https://example.test/v1/chat/completions"
    assert transport.requests[0]["headers"]["authorization"] == "Bearer secret"
    assert transport.requests[0]["payload"]["messages"] == [
        {"role": "user", "content": "say hello"}
    ]


@pytest.mark.asyncio
async def test_openai_endpoint_options_and_system_prompt_shape_request() -> None:
    transport = FakeTransport({"choices": [{"message": {"role": "assistant", "content": "ok"}}]})
    reasoning = openai_chat_completions_effort_reasoning(
        supported_efforts=("low", "high"),
        default=ReasoningRequest(mode="enabled", effort="high"),
    )
    reasoning.capability.supported_summaries = ("auto",)
    reasoning.capability.default.summary = "auto"
    assert reasoning.profile is not None
    reasoning.profile.summary = {"auto": {"summary_format": "brief"}}
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1", api_path="responses/chat"),
        request_options={
            "seed": 7,
            "model": "wrong-model",
            "messages": [],
            "stream": True,
            "temperature": 1.9,
            "max_tokens": 999,
            "tools": [{"type": "wrong"}],
        },
        reasoning_encoder=ReasoningPayloadEncoder(reasoning.profile),
        transport=transport,
    )
    model = ModelMetadata(
        model_id="reasoning-model",
        provider_id="glm",
        endpoint_id="reasoning",
        temperature=0.2,
        max_output_tokens=4096,
        supports_streaming=False,
        reasoning=reasoning.capability,
        reasoning_request=reasoning.capability.default,
    )

    events = [
        event
        async for event in provider.stream(
            model=model,
            system_prompt="System instructions.",
            messages=[
                ModelMessage.text(
                    role="harness",
                    text="Compacted conversation.",
                    semantic_tag="conversation-summary",
                ),
                ModelMessage.text(role="user", text="hello"),
            ],
        )
    ]

    assert [event.type for event in events] == ["text_delta", "done"]
    request = transport.requests[0]
    assert request["url"] == "https://example.test/v1/responses/chat"
    assert request["payload"]["messages"] == [
        {"role": "system", "content": "System instructions."},
        {
            "role": "user",
            "content": ("<conversation-summary>\nCompacted conversation.\n</conversation-summary>"),
        },
        {"role": "user", "content": "hello"},
    ]
    assert request["payload"]["stream"] is False
    assert request["payload"]["model"] == "reasoning-model"
    assert request["payload"]["temperature"] == 0.2
    assert request["payload"]["max_tokens"] == 4096
    assert request["payload"]["reasoning_effort"] == "high"
    assert request["payload"]["summary_format"] == "brief"
    assert request["payload"]["seed"] == 7
    assert "tools" not in request["payload"]


@pytest.mark.asyncio
async def test_openai_endpoint_capabilities_gate_tools_and_encode_images() -> None:
    transport = FakeTransport({"choices": [{"message": {"role": "assistant", "content": "ok"}}]})
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), transport=transport
    )
    message = ModelMessage(
        role="user",
        content=[
            TextContent(text="describe"),
            ImageContent(uri="data:image/png;base64,abc", media_type="image/png"),
        ],
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(
                model_id="image_input-model",
                provider_id="glm",
                supports_streaming=False,
                supports_tools=False,
                supports_image_input=True,
            ),
            messages=[message],
            tools=[{"name": "Read", "parameters_schema": {"type": "object"}}],
        )
    ]

    assert [event.type for event in events] == ["text_delta", "done"]
    payload = transport.requests[0]["payload"]
    assert "tools" not in payload
    assert payload["messages"][0]["content"] == [
        {"type": "text", "text": "describe"},
        {
            "type": "image_url",
            "image_url": {"url": "data:image/png;base64,abc"},
        },
    ]


@pytest.mark.asyncio
async def test_openai_endpoint_rejects_images_when_multimodal_is_disabled() -> None:
    transport = FakeTransport({"choices": [{"message": {"role": "assistant", "content": "ok"}}]})
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), transport=transport
    )
    message = ModelMessage(
        role="user",
        content=[ImageContent(uri="data:image/png;base64,abc", media_type="image/png")],
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(
                model_id="text-model",
                provider_id="glm",
                supports_image_input=False,
            ),
            messages=[message],
        )
    ]

    assert [event.type for event in events] == ["error"]
    assert events[0].error == "model endpoint does not support image input"
    assert transport.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True], ids=["json", "sse"])
async def test_tool_support_stays_fixed_while_consuming_a_response(streaming: bool) -> None:
    tool_call = {
        "id": "call_1",
        "type": "function",
        "function": {"name": "Read", "arguments": "{}"},
    }
    transport: FakeTransport | FakeStreamingTransport
    if streaming:
        transport = FakeStreamingTransport(
            [
                {"choices": [{"delta": {"content": "hello"}}]},
                {"choices": [{"delta": {"tool_calls": [{"index": 0, **tool_call}]}}]},
            ]
        )
    else:
        transport = FakeTransport(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "hello",
                            "tool_calls": [tool_call],
                        }
                    }
                ]
            }
        )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), transport=transport
    )
    model = ModelMetadata(
        model_id="text-model", provider_id="glm", supports_tools=False, supports_streaming=streaming
    )
    events = provider.stream(model=model, messages=[ModelMessage.text(role="user", text="hello")])
    assert (await anext(events)).text == "hello"
    model.supports_tools = True
    remaining = [event async for event in events]
    assert [event.type for event in remaining] == ["error"]
    assert "without tool support" in (remaining[0].error or "")


@pytest.mark.asyncio
async def test_chat_completions_streams_text_chunks() -> None:
    transport = FakeStreamingTransport(
        [
            {"choices": [{"delta": {"content": "hel"}}]},
            {"choices": [{"delta": {"content": "lo"}, "finish_reason": "stop"}]},
            {"usage": {"prompt_tokens": 3, "completion_tokens": 2}, "choices": []},
        ]
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), api_key="secret", transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(model_id="glm-test", provider_id="glm"),
            messages=[ModelMessage.text(role="user", text="say hello")],
        )
    ]

    assert [event.type for event in events] == ["text_delta", "text_delta", "done"]
    assert [events[0].text, events[1].text] == ["hel", "lo"]
    assert events[-1].usage is not None
    assert events[-1].usage.input_tokens == 3
    assert transport.requests[0]["payload"]["stream"] is True


@pytest.mark.parametrize(
    ("cache_fields", "expected_cache_read"),
    [
        pytest.param({"prompt_cache_hit_tokens": 6, "prompt_cache_miss_tokens": 4}, 6, id="hits"),
        pytest.param({"cached_tokens": 5}, 5, id="flat-cached-tokens"),
        pytest.param(
            {"prompt_tokens_details": {"cached_tokens": 0}, "prompt_cache_hit_tokens": 6},
            0,
            id="standard-zero-wins",
        ),
        pytest.param(
            {"prompt_tokens_details": {"cached_tokens": None}, "cached_tokens": 5},
            5,
            id="standard-null",
        ),
        pytest.param(
            {"prompt_tokens_details": {"cached_tokens": -1}, "prompt_cache_hit_tokens": 6},
            6,
            id="invalid-standard-count",
        ),
        pytest.param(
            {"prompt_tokens_details": {"cached_tokens": 12}, "prompt_cache_hit_tokens": 6},
            6,
            id="standard-count-exceeds-input",
        ),
        pytest.param({"cached_tokens": 12}, 0, id="compatibility-count-exceeds-input"),
        pytest.param({}, 0, id="cache-unreported"),
    ],
)
async def test_chat_completions_reads_cache_usage_from_json(
    cache_fields: dict[str, Any], expected_cache_read: int
) -> None:
    transport = FakeTransport(
        {
            "choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2, **cache_fields},
        }
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(model_id="test", provider_id="test", supports_streaming=False),
            messages=[],
        )
    ]

    assert events[-1].type == "done"
    assert events[-1].usage == Usage(
        input_tokens=10, output_tokens=2, cache_read_tokens=expected_cache_read
    )


@pytest.mark.parametrize(
    ("reports", "expected_cache_read"),
    [
        pytest.param(
            [
                {
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 2,
                        "prompt_cache_hit_tokens": 6,
                    }
                }
            ],
            6,
            id="finish-chunk-with-choices",
        ),
        pytest.param(
            [
                {
                    "x_groq": {
                        "usage": {
                            "prompt_tokens": 10,
                            "completion_tokens": 2,
                            "prompt_tokens_details": {"cached_tokens": 6},
                        }
                    }
                }
            ],
            6,
            id="groq-usage-envelope",
        ),
        pytest.param(
            [
                {
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 2,
                        "prompt_tokens_details": {"cached_tokens": 6},
                    },
                    "x_groq": {"usage": {"prompt_tokens": "unavailable"}},
                }
            ],
            6,
            id="valid-standard-usage-with-invalid-extension-total",
        ),
        pytest.param(
            [
                {
                    "x_groq": {
                        "usage": {
                            "prompt_tokens": 10,
                            "completion_tokens": 2,
                            "prompt_cache_hit_tokens": 6,
                        }
                    }
                }
            ],
            0,
            id="extension-uses-only-its-own-cache-field",
        ),
        pytest.param(
            [
                {
                    "usage": None,
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "delta": {},
                            "usage": {
                                "prompt_tokens": 10,
                                "completion_tokens": 2,
                                "cached_tokens": 6,
                            },
                        }
                    ],
                }
            ],
            6,
            id="choice-usage-envelope",
        ),
        pytest.param(
            [
                {"usage": {"prompt_tokens": 10, "prompt_tokens_details": {"cached_tokens": 6}}},
                {"choices": [], "usage": {"completion_tokens": 2}},
            ],
            6,
            id="split-usage",
        ),
        pytest.param(
            [
                {
                    "usage": {
                        "prompt_tokens_details": {"cached_tokens": 12},
                        "prompt_cache_hit_tokens": 6,
                    }
                },
                {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}},
            ],
            6,
            id="validate-cache-candidates-after-input-arrives",
        ),
        pytest.param(
            [
                {
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 2,
                        "prompt_tokens_details": {"cached_tokens": 0},
                    }
                },
                {
                    "choices": [],
                    "x_groq": {
                        "usage": {
                            "prompt_tokens": 8,
                            "completion_tokens": 1,
                            "prompt_tokens_details": {"cached_tokens": 6},
                        }
                    },
                },
            ],
            0,
            id="standard-zero-survives-later-compatibility-report",
        ),
    ],
)
async def test_chat_completions_collects_cache_usage_across_stream_chunks(
    reports: list[dict[str, Any]], expected_cache_read: int
) -> None:
    finish_report, *trailing_reports = reports
    transport = FakeStreamingTransport(
        [
            {"choices": [{"delta": {"content": "hello"}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}], **finish_report},
            *trailing_reports,
        ]
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(model_id="test", provider_id="test"), messages=[]
        )
    ]

    assert [event.type for event in events] == ["text_delta", "done"]
    assert events[-1].usage == Usage(
        input_tokens=10, output_tokens=2, cache_read_tokens=expected_cache_read
    )


@pytest.mark.parametrize("streaming", [False, True], ids=["json", "sse"])
async def test_chat_completions_leaves_unreported_usage_unknown(streaming: bool) -> None:
    transport = (
        FakeStreamingTransport(
            [{"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": None}]
        )
        if streaming
        else FakeTransport(
            {"choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}]}
        )
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(model_id="test", provider_id="test", supports_streaming=streaming),
            messages=[],
        )
    ]

    assert events[-1].type == "done"
    assert events[-1].usage is None


@pytest.mark.asyncio
async def test_chat_completions_rejects_text_stream_without_finish_reason() -> None:
    transport = FakeStreamingTransport(
        [
            {"choices": [{"delta": {"content": "truncated"}}]},
        ]
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(model_id="glm-test", provider_id="glm"),
            messages=[ModelMessage.text(role="user", text="say hello")],
        )
    ]

    assert [event.type for event in events] == ["text_delta", "error"]
    assert events[-1].error == "provider stream ended without finish_reason"


@pytest.mark.asyncio
async def test_chat_completions_rejects_reasoning_stream_without_finish_reason() -> None:
    transport = FakeStreamingTransport(
        [
            {"choices": [{"delta": {"reasoning_content": "unfinished reasoning"}}]},
        ]
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(
                model_id="glm-test",
                provider_id="glm",
                reasoning=_OPENAI_REASONING.capability,
            ),
            messages=[ModelMessage.text(role="user", text="think")],
        )
    ]

    assert [event.type for event in events] == ["reasoning_delta", "error"]
    assert events[-1].error == "provider stream ended without finish_reason"


@pytest.mark.asyncio
async def test_chat_completions_maps_tool_calls_and_schemas() -> None:
    transport = FakeTransport(
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "Read",
                                    "arguments": '{"path": "README.md"}',
                                },
                            },
                            {
                                "id": "call_2",
                                "type": "function",
                                "function": {
                                    "name": "Read",
                                    "arguments": '{"path": "CHANGELOG.md"}',
                                },
                            },
                        ],
                    }
                }
            ]
        }
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="http://localhost:8000/v1"), transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(model_id="local", provider_id="local"),
            messages=[ModelMessage.text(role="user", text="read")],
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
        "tool_call_delta",
        "tool_call_delta",
        "done",
    ]
    assert [
        event.tool_call_delta.model_dump()
        for event in events[:-1]
        if event.tool_call_delta is not None
    ] == [
        {
            "index": 0,
            "id_delta": "call_1",
            "name_delta": "Read",
            "arguments_delta": '{"path": "README.md"}',
        },
        {
            "index": 1,
            "id_delta": "call_2",
            "name_delta": "Read",
            "arguments_delta": '{"path": "CHANGELOG.md"}',
        },
    ]
    assert transport.requests[0]["payload"]["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "Read",
                "description": "Read a file.",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                },
            },
        }
    ]


@pytest.mark.asyncio
async def test_chat_completions_streams_tool_call_chunks() -> None:
    transport = FakeStreamingTransport(
        [
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "function": {"name": "Read", "arguments": ""},
                                },
                                {"index": 1, "id": "call_2", "function": {"name": "Read"}},
                            ]
                        }
                    }
                ]
            },
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "type": "function",
                                    "function": {"arguments": '{"path"'},
                                },
                                {
                                    "index": 1,
                                    "type": "function",
                                    "function": {
                                        "arguments": '{"path": "CHANGELOG.md"}',
                                    },
                                },
                            ]
                        }
                    }
                ]
            },
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "function": {"arguments": ': "README.md"}'},
                                }
                            ]
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            },
        ]
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="http://localhost:8000/v1"), transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(model_id="local", provider_id="local"),
            messages=[ModelMessage.text(role="user", text="read")],
        )
    ]

    assert [event.type for event in events] == [
        "tool_call_delta",
        "tool_call_delta",
        "tool_call_delta",
        "tool_call_delta",
        "tool_call_delta",
        "done",
    ]
    assert [
        event.tool_call_delta.model_dump()
        for event in events[:-1]
        if event.tool_call_delta is not None
    ] == [
        {
            "index": 0,
            "id_delta": "call_1",
            "name_delta": "Read",
            "arguments_delta": "",
        },
        {
            "index": 1,
            "id_delta": "call_2",
            "name_delta": "Read",
            "arguments_delta": None,
        },
        {
            "index": 0,
            "id_delta": "",
            "name_delta": "",
            "arguments_delta": '{"path"',
        },
        {
            "index": 1,
            "id_delta": "",
            "name_delta": "",
            "arguments_delta": '{"path": "CHANGELOG.md"}',
        },
        {
            "index": 0,
            "id_delta": "",
            "name_delta": "",
            "arguments_delta": ': "README.md"}',
        },
    ]


@pytest.mark.asyncio
async def test_chat_completions_preserves_empty_response_completion() -> None:
    transport = FakeTransport(
        {
            "choices": [
                {
                    "message": {"role": "assistant", "content": ""},
                    "finish_reason": "stop",
                }
            ]
        }
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(model_id="glm-test", provider_id="glm"),
            messages=[
                ModelMessage.text(role="user", text="say hello"),
            ],
        )
    ]

    assert [event.type for event in events] == ["done"]
    assert events[0].completion is not None
    assert events[0].completion.finish_reason == "stop"


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    ("message", "reason", "normalized_reason", "has_reasoning", "text"),
    [
        ({}, "stop", "stop", False, ""),
        ({}, "length", "length", False, ""),
        ({}, "content_filter", "content_filter", False, ""),
        ({"reasoning_content": "hidden thinking"}, "stop", "stop", True, ""),
        ({"refusal": "Cannot comply."}, "stop", "content_filter", False, "Cannot comply."),
        (
            {"tool_calls": [{"id": "call_1", "function": {"name": "Read", "arguments": "{"}}]},
            "length",
            "length",
            False,
            "",
        ),
    ],
)
async def test_chat_completion_terminal_facts_survive_empty_or_unusable_output(
    streaming, message, reason, normalized_reason, has_reasoning, text
) -> None:
    response = {
        "choices": [{"delta" if streaming else "message": message, "finish_reason": reason}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 3},
    }
    transport = (
        FakeStreamingTransport([{"choices": [{"delta": {}}]}, response])
        if streaming
        else FakeTransport(response)
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test"), transport=transport
    )
    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(model_id="test", provider_id="test"), messages=[]
        )
    ]
    assert events[-1].type == "done"
    assert events[-1].completion is not None and events[-1].usage is not None
    assert events[-1].completion.finish_reason == normalized_reason
    assert events[-1].completion.provider_finish_reason == reason
    assert events[-1].completion.has_reasoning is has_reasoning
    assert events[-1].usage.output_tokens == 3
    assert "".join(event.text or "" for event in events) == text
    assert not any(event.type in {"error", "retry_scheduled"} for event in events)
    assert len(transport.requests) == 1


@pytest.mark.asyncio
async def test_chat_completions_reports_error_response_body() -> None:
    transport = FakeTransport(
        {
            "error": {
                "message": "unknown model",
                "code": "model_not_found",
            }
        }
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(model_id="missing-model", provider_id="glm"),
            messages=[
                ModelMessage.text(role="user", text="say hello"),
            ],
        )
    ]

    assert [event.type for event in events] == ["error"]
    assert events[0].error == "unknown model (model_not_found)"


@pytest.mark.asyncio
async def test_chat_completions_sends_assistant_tool_call_history() -> None:
    transport = FakeTransport({"choices": [{"message": {"role": "assistant", "content": "done"}}]})
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="http://localhost:8000/v1"), transport=transport
    )
    assistant = ModelMessage.text(role="assistant", text="").model_copy(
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
    tool_result = ModelMessage.text(
        role="tool_result",
        text="contents",
    ).model_copy(
        update={"tool_result": ToolResultReference(tool_call_id="call_1", tool_name="Read")}
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(model_id="local", provider_id="local"),
            messages=[
                ModelMessage.text(role="user", text="read"),
                assistant,
                tool_result,
            ],
        )
    ]

    assert [event.type for event in events] == ["text_delta", "done"]
    assert transport.requests[0]["payload"]["messages"] == [
        {"role": "user", "content": "read"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "Read",
                        "arguments": '{"path": "README.md"}',
                    },
                }
            ],
        },
        {"role": "tool", "content": "contents", "tool_call_id": "call_1"},
    ]


@pytest.mark.asyncio
async def test_chat_completions_connection_check_reports_status() -> None:
    success_transport = FakeTransport({"choices": [{"message": {"content": "ok"}}]})
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1", provider_id="glm"),
        transport=success_transport,
    )

    success = await provider.check_connection(ModelMetadata(model_id="glm-test", provider_id="glm"))

    assert success.ok is True
    assert success.provider_id == "glm"
    assert success.model_id == "glm-test"

    failed_transport = FakeTransport(RuntimeError("network down"))
    failed_provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1", provider_id="glm"),
        transport=failed_transport,
    )

    failed = await failed_provider.check_connection(
        ModelMetadata(model_id="glm-test", provider_id="glm")
    )

    assert failed.ok is False
    assert failed.message == "network down"

    empty_transport = FakeTransport(
        {
            "choices": [
                {
                    "message": {"content": ""},
                    "finish_reason": "stop",
                }
            ]
        }
    )
    empty_provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1", provider_id="glm"),
        transport=empty_transport,
    )

    empty = await empty_provider.check_connection(
        ModelMetadata(model_id="glm-test", provider_id="glm")
    )

    assert empty.ok is False
    assert empty.message == "provider returned an empty assistant message"
    assert empty.error_code == "model_empty_response"


@pytest.mark.asyncio
async def test_chat_completions_emits_reasoning_delta_from_response() -> None:
    transport = FakeTransport(
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "The answer is 4.",
                        "reasoning_content": "Let me compute 2 + 2.",
                    }
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 4},
        }
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), api_key="secret", transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(
                model_id="glm-test",
                provider_id="glm",
                reasoning=_OPENAI_REASONING.capability,
            ),
            messages=[ModelMessage.text(role="user", text="2+2")],
        )
    ]

    assert [event.type for event in events] == [
        "reasoning_delta",
        "text_delta",
        "done",
    ]
    assert events[0].reasoning_content == "Let me compute 2 + 2."
    assert events[1].text == "The answer is 4."


@pytest.mark.asyncio
async def test_chat_completions_emits_reasoning_delta_from_stream_chunks() -> None:
    transport = FakeStreamingTransport(
        [
            {"choices": [{"delta": {"reasoning_content": "Thinking"}}]},
            {"choices": [{"delta": {"reasoning_content": "..."}}]},
            {"choices": [{"delta": {"content": "Done"}, "finish_reason": "length"}]},
            {"usage": {"prompt_tokens": 3, "completion_tokens": 3}, "choices": []},
        ]
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), api_key="secret", transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(
                model_id="glm-test",
                provider_id="glm",
                reasoning=_OPENAI_REASONING.capability,
            ),
            messages=[ModelMessage.text(role="user", text="go")],
        )
    ]

    assert [event.type for event in events] == [
        "reasoning_delta",
        "reasoning_delta",
        "text_delta",
        "done",
    ]
    assert [event.reasoning_content for event in events[:2]] == ["Thinking", "..."]
    assert events[2].text == "Done"
    assert events[-1].completion is not None
    assert events[-1].completion.finish_reason == "length"


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("configured", [False, True])
async def test_reasoning_response_and_replay_are_independent_of_request_controls(
    streaming: bool, configured: bool
) -> None:
    reasoning = (
        openai_chat_completions_effort_reasoning() if configured else EndpointReasoningConfig()
    )
    response = {"reasoning_content": "Compute the result.", "content": "4"}
    transport = (
        FakeStreamingTransport([{"choices": [{"delta": response, "finish_reason": "stop"}]}])
        if streaming
        else FakeTransport({"choices": [{"message": response, "finish_reason": "stop"}]})
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test"),
        transport=transport,
        reasoning_encoder=ReasoningPayloadEncoder(reasoning.profile),
        reasoning_text_field="reasoning_content",
    )
    model = ModelMetadata(
        provider_id=provider.provider_id,
        model_id="compatible-model",
        reasoning=reasoning.capability,
        reasoning_request=ReasoningRequest(effort="max") if configured else ReasoningRequest(),
    )
    events = [event async for event in provider.stream(model=model, messages=[])]
    assert [event.type for event in events] == [
        "reasoning_delta",
        "text_delta",
        "done",
    ]
    assert events[0].reasoning_content == response["reasoning_content"]
    assert transport.requests[0]["payload"].get("reasoning_effort") == (
        "max" if configured else None
    )
    assistant = ModelMessage(
        role="assistant",
        content=[TextContent(text="4")],
        reasoning_content=response["reasoning_content"],
    )
    model = model.model_copy(
        update={
            "reasoning": EndpointReasoningConfig().capability,
            "reasoning_request": ReasoningRequest(),
        }
    )
    provider.reasoning_encoder = ReasoningPayloadEncoder(None)
    _ = [event async for event in provider.stream(model=model, messages=[assistant])]
    assert transport.requests[1]["payload"]["messages"][0] == {"role": "assistant", **response}


@pytest.mark.asyncio
async def test_chat_completions_reasoning_only_response_is_not_empty() -> None:
    transport = FakeTransport(
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "reasoning_content": "Only reasoning, no content.",
                    }
                }
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 5},
        }
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), api_key="secret", transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(
                model_id="glm-test",
                provider_id="glm",
                reasoning=_OPENAI_REASONING.capability,
            ),
            messages=[ModelMessage.text(role="user", text="think")],
        )
    ]

    assert [event.type for event in events] == [
        "reasoning_delta",
        "done",
    ]
    assert events[0].reasoning_content == "Only reasoning, no content."


@pytest.mark.asyncio
async def test_openai_chat_completions_preserves_reasoning_for_display_and_tool_continuation() -> (
    None
):
    transport = FakeTransport(
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "reasoning_content": "I should inspect the file.",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "Read",
                                    "arguments": '{"path":"README.md"}',
                                },
                            }
                        ],
                    }
                }
            ]
        }
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(
                model_id="glm-test",
                provider_id="glm",
                reasoning=_OPENAI_REASONING.capability,
            ),
            messages=[ModelMessage.text(role="user", text="read")],
        )
    ]

    assert [event.type for event in events] == [
        "reasoning_delta",
        "tool_call_delta",
        "done",
    ]


@pytest.mark.asyncio
async def test_chat_completions_emits_reasoning_delta_from_bare_reasoning_field() -> None:
    transport = FakeTransport(
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "The answer is 4.",
                        "reasoning": "Let me compute 2 + 2.",
                    }
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 4},
        }
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), api_key="secret", transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(
                model_id="glm-test",
                provider_id="glm",
                reasoning=_OPENAI_REASONING.capability,
            ),
            messages=[ModelMessage.text(role="user", text="2+2")],
        )
    ]

    assert [event.type for event in events] == [
        "reasoning_delta",
        "text_delta",
        "done",
    ]
    assert events[0].reasoning_content == "Let me compute 2 + 2."
    assert events[1].text == "The answer is 4."


@pytest.mark.asyncio
async def test_chat_completions_extracts_bare_reasoning_block_array() -> None:
    transport = FakeTransport(
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "Done.",
                        "reasoning": [{"text": "chunk one "}, "chunk two"],
                    }
                }
            ]
        }
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(
                model_id="glm-test",
                provider_id="glm",
                reasoning=_OPENAI_REASONING.capability,
            ),
            messages=[ModelMessage.text(role="user", text="go")],
        )
    ]

    assert [event.type for event in events] == [
        "reasoning_delta",
        "text_delta",
        "done",
    ]
    assert events[0].reasoning_content == "chunk one chunk two"


@pytest.mark.asyncio
async def test_chat_completions_prefers_reasoning_content_over_bare_reasoning() -> None:
    transport = FakeTransport(
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "Done.",
                        "reasoning_content": "",
                        "reasoning": "fallback thinking",
                    }
                }
            ]
        }
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(
                model_id="glm-test",
                provider_id="glm",
                reasoning=_OPENAI_REASONING.capability,
            ),
            messages=[ModelMessage.text(role="user", text="go")],
        )
    ]

    assert [event.type for event in events] == [
        "reasoning_delta",
        "text_delta",
        "done",
    ]
    assert events[0].reasoning_content == "fallback thinking"


@pytest.mark.asyncio
async def test_chat_completions_emits_bare_reasoning_stream_delta() -> None:
    transport = FakeStreamingTransport(
        [
            {"choices": [{"delta": {"reasoning": "Thinking"}}]},
            {"choices": [{"delta": {"reasoning": "..."}}]},
            {"choices": [{"delta": {"content": "Done"}, "finish_reason": "stop"}]},
        ]
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), api_key="secret", transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(
                model_id="glm-test",
                provider_id="glm",
                reasoning=_OPENAI_REASONING.capability,
            ),
            messages=[ModelMessage.text(role="user", text="go")],
        )
    ]

    assert [event.type for event in events] == [
        "reasoning_delta",
        "reasoning_delta",
        "text_delta",
        "done",
    ]
    assert [event.reasoning_content for event in events[:2]] == ["Thinking", "..."]
    assert events[2].text == "Done"


@pytest.mark.asyncio
async def test_openai_chat_completions_preserves_bare_reasoning_for_tool_continuation() -> None:
    transport = FakeStreamingTransport(
        [
            {"choices": [{"delta": {"reasoning": "I should inspect the file."}}]},
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "Read", "arguments": "{}"},
                                }
                            ]
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            },
        ]
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"), transport=transport
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(
                model_id="glm-test",
                provider_id="glm",
                reasoning=_OPENAI_REASONING.capability,
            ),
            messages=[ModelMessage.text(role="user", text="read")],
        )
    ]

    assert [event.type for event in events] == [
        "reasoning_delta",
        "tool_call_delta",
        "done",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", [None, "reasoning_content", "reasoning"])
async def test_empty_reasoning_tool_history_uses_target_field(field) -> None:
    transport = FakeTransport({"choices": [{"message": {"role": "assistant", "content": "ok"}}]})
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"),
        transport=transport,
        reasoning_text_field=field,
    )
    assistant = ModelMessage.text(role="assistant", text="").model_copy(
        update={
            "tool_calls": [
                ToolCallRequest(
                    id="call_1",
                    name="Read",
                    arguments={"path": "README.md"},
                )
            ],
        }
    )
    result = ModelMessage.text(role="tool_result", text="File contents.").model_copy(
        update={"tool_result": ToolResultReference(tool_call_id="call_1", tool_name="Read")}
    )
    history = [
        ModelMessage.text(role="user", text="read"),
        assistant,
        result,
    ]
    history = [ModelMessage.model_validate_json(m.model_dump_json()) for m in history]
    before = [m.model_dump_json() for m in history]

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(model_id="target-model", provider_id="target"),
            messages=history,
            tools=[{"name": "Read", "parameters_schema": {"type": "object"}}],
        )
    ]

    assert [event.type for event in events] == ["text_delta", "done"]
    sent = transport.requests[0]["payload"]["messages"]
    assert sent == [
        {"role": "user", "content": "read"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "Read", "arguments": '{"path": "README.md"}'},
                }
            ],
            **({field: ""} if field is not None else {}),
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "File contents."},
    ]
    assert [m.model_dump_json() for m in history] == before


@pytest.mark.asyncio
async def test_provider_retries_transient_failure_before_any_response_event() -> None:
    transport = SequencedTransport(
        [
            ProviderTransportError("provider request timed out", retryable=True),
            {
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            },
        ]
    )
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(
            base_url="https://example.test/v1",
            retry_policy=ProviderRetryPolicy(
                max_attempts=2,
                initial_backoff_seconds=0,
                max_backoff_seconds=0,
            ),
        ),
        transport=transport,
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(
                model_id="glm-test",
                provider_id="glm",
                supports_streaming=False,
            ),
            messages=[ModelMessage.text(role="user", text="hello")],
        )
    ]

    assert [event.type for event in events] == ["retry_scheduled", "text_delta", "done"]
    assert events[0].retry is not None
    assert events[0].retry.attempt == 2
    assert len(transport.requests) == 2


@pytest.mark.asyncio
async def test_provider_does_not_retry_after_partial_stream_output() -> None:
    transport = PartialFailureStreamingTransport([])
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(
            base_url="https://example.test/v1",
            retry_policy=ProviderRetryPolicy(
                max_attempts=3,
                initial_backoff_seconds=0,
                max_backoff_seconds=0,
            ),
        ),
        transport=transport,
    )

    events = [
        event
        async for event in provider.stream(
            model=ModelMetadata(model_id="glm-test", provider_id="glm"),
            messages=[ModelMessage.text(role="user", text="hello")],
        )
    ]

    assert [event.type for event in events] == ["text_delta", "error"]
    assert len(transport.requests) == 1


@pytest.mark.asyncio
async def test_structured_output_request_is_gated_by_endpoint_capability() -> None:
    response = {"choices": [{"message": {"role": "assistant", "content": '{"ok":true}'}}]}
    transport = FakeTransport(response)
    provider = OpenAIChatCompletionsProvider(
        HTTPConnection(base_url="https://example.test/v1"),
        transport=transport,
        request_options={"response_format": {"type": "json_object"}},
    )
    message = ModelMessage.text(role="user", text="hello")

    rejected = [
        event
        async for event in provider.stream(
            model=ModelMetadata(model_id="text", provider_id="glm"),
            messages=[message],
        )
    ]
    accepted = [
        event
        async for event in provider.stream(
            model=ModelMetadata(
                model_id="json",
                provider_id="glm",
                supports_structured_output=True,
                supports_streaming=False,
            ),
            messages=[message],
        )
    ]

    assert [event.type for event in rejected] == ["error"]
    assert "structured output support" in (rejected[0].error or "")
    assert [event.type for event in accepted] == ["text_delta", "done"]
    assert transport.requests[0]["payload"]["response_format"] == {"type": "json_object"}
