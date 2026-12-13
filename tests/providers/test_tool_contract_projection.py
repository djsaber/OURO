import json
from dataclasses import asdict

import httpx
import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.session import QueuedInput
from ouro.kernel.tool import ToolDefinition
from ouro.providers import (
    AnthropicMessagesProvider,
    OpenAIChatCompletionsProvider,
    OpenAIResponsesProvider,
)
from ouro.providers.engine import EngineProvider
from ouro.providers.http_provider import HTTPConnection
from ouro.providers.http_transport import HttpxProviderHTTPTransport
from ouro.serialization.provider import ModelMetadata, RuntimeAdapter
from tests.app.support import Harness, Host, Runtime
from tests.providers.responses_fixtures import message, terminal


@pytest.mark.parametrize("protocol", ["responses", "chat_completions", "messages"])
async def test_protocols_send_and_persist_the_same_host_tool_contract(tmp_path, protocol):
    requests = []
    responses = {
        "responses": terminal([message("done")])["response"],
        "chat_completions": {
            "choices": [
                {"message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}
            ]
        },
        "messages": {
            "type": "message",
            "content": [{"type": "text", "text": "done"}],
            "stop_reason": "end_turn",
        },
    }

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=responses[protocol])

    definitions = {
        name: ToolDefinition(
            name,
            "Original description.",
            {"type": "object", "properties": {}},
            batch_behavior="exclusive",
        )
        for name in ("Boundary_builtin", "Boundary_user_plugin", "Boundary_mcp")
    }
    originals = [asdict(tool) for tool in definitions.values()]
    provider_type = {
        "responses": OpenAIResponsesProvider,
        "chat_completions": OpenAIChatCompletionsProvider,
        "messages": AnthropicMessagesProvider,
    }[protocol]

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = RuntimeAdapter(
            provider_type(
                HTTPConnection(base_url="https://provider.invalid"),
                transport=HttpxProviderHTTPTransport(client),
            ),
            ModelMetadata(
                max_output_tokens=8192,
                model_id="test",
                provider_id="test",
                supports_streaming=False,
            ),
        )
        with SQLiteStore(tmp_path) as store:
            host = Host(EngineProvider(adapter))
            host.tools = definitions
            harness = Harness(store, host, Runtime())
            sid = harness.create()
            await harness.sessions.enqueue(
                sid, QueuedInput({"text": "Describe the available tools."})
            )
            run = await harness.engine.serve_one()
            assert run.status == "completed"
            saved = store.query.get_latest_request(sid)
            assert saved == store.query.get_latest_request(sid)

    assert len(requests) == 1
    wire_tools = requests[0]["tools"]
    if protocol == "chat_completions":
        wire_tools = [tool["function"] for tool in wire_tools]
    schema_key = "input_schema" if protocol == "messages" else "parameters"
    description = (
        "Original description.\n\nCall this tool alone. If combined with other calls, none execute."
    )
    assert [tool["name"] for tool in wire_tools] == [tool["name"] for tool in originals]
    assert all(tool["description"] == description for tool in wire_tools)
    assert all(tool[schema_key] == originals[0]["parameters_schema"] for tool in wire_tools)
    assert [asdict(tool) for tool in definitions.values()] == originals
    assert saved is not None
    assert all(
        tool["description"] == description for tool in saved.header.context["manifest"]["tools"]
    )
