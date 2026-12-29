import json

import httpx
import pytest

from ouro.kernel.driver import DriverFinished
from ouro.kernel.session import QueuedInput
from ouro.kernel.tool import ToolCallRecord, ToolDefinition
from ouro.providers import (
    AnthropicMessagesProvider,
    OpenAIChatCompletionsProvider,
    OpenAIResponsesProvider,
)
from ouro.providers.engine import EngineProvider
from ouro.providers.http_provider import HTTPConnection
from ouro.providers.http_transport import HttpxProviderHTTPTransport
from ouro.serialization.provider import ModelMetadata, RuntimeAdapter
from tests.providers.responses_fixtures import message, terminal


@pytest.mark.parametrize("wire", ["responses", "chat", "anthropic"])
async def test_configured_provider_encodes_request_and_applies_auth(home, wire):
    requests = []

    def respond(request):
        requests.append(request)
        if wire == "responses":
            data = terminal([message("success")])["response"]
        elif wire == "chat":
            data = {
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "success"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10},
            }
        else:
            data = {
                "role": "assistant",
                "type": "message",
                "content": [{"type": "text", "text": "success"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 20, "output_tokens": 10},
            }
        return httpx.Response(200, json=data)

    factories = {
        "responses": OpenAIResponsesProvider,
        "chat": OpenAIChatCompletionsProvider,
        "anthropic": AnthropicMessagesProvider,
    }
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        native = factories[wire](
            HTTPConnection("https://fixture.invalid"),
            api_key="fixture-key",
            transport=HttpxProviderHTTPTransport(client),
        )
        adapter = RuntimeAdapter(
            native,
            ModelMetadata(
                model_id="model",
                provider_id="provider",
                endpoint_id="endpoint",
                max_output_tokens=128,
                supports_streaming=False,
            ),
        )
        with home(None) as h:
            h.host.provider = EngineProvider(adapter)
            sid = h.create()
            await h.sessions.enqueue(sid, QueuedInput({"text": "input"}))

            async def driver(ctx, resume):
                await ctx.execute_tools(
                    (ToolCallRecord("batch", "driver-call", 0, "Read"),), checkpoint="after"
                )
                response = await ctx.request_model()
                return DriverFinished(response.text, response.response_id)

            h.host.drivers["workflow"] = driver
            h.host.tools["Read"] = ToolDefinition("Read", "Read a file")
            run = await h.engine.run_next(sid, driver_id="workflow")
            assert run.status == "completed", run.error
            assert h.store.query.list_messages(sid).messages[-1].content == "success"
            assert h.store.usage.query_run_usage(run.run_id).input_tokens == 20
        (sent,) = requests
        body = json.loads(sent.content)
        assert "tool-output" in str(body) and "driver-call" in str(body)
        assert "input" in str(body) and "Instructions" in str(body)
        assert "fixture-key" in (sent.headers.get("x-api-key") or sent.headers["authorization"])
