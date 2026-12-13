import json

import httpx
import pytest

from ouro.kernel.driver import DriverFinished
from ouro.kernel.ports.extensions import SkillPackage
from ouro.kernel.ports.provider import StreamChunk
from ouro.kernel.session import QueuedInput
from ouro.kernel.tool import ToolCallRecord, ToolDefinition
from ouro.mcp.models import MCPRemoteTool, MCPServerConfig
from ouro.mcp.tool_adapter import adapt_mcp_tool
from ouro.providers import (
    AnthropicMessagesProvider,
    OpenAIChatCompletionsProvider,
    OpenAIResponsesProvider,
)
from ouro.providers.engine import EngineProvider
from ouro.providers.http_provider import HTTPConnection
from ouro.providers.http_transport import HttpxProviderHTTPTransport
from ouro.serialization.provider import ModelMetadata, RuntimeAdapter
from ouro.skills import available_skills
from ouro.skills.models import SkillCatalog, SkillMetadata
from ouro.tools.base import ToolResult
from ouro.tools.engine import EngineTools
from ouro.tools.registry import ToolRegistry
from tests.providers.responses_fixtures import message, terminal

from .support import Script, reply, tool_call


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
        assert "driver-tool-result" in str(body) and "driver-call" in str(body)
        assert "input" in str(body) and "Instructions" in str(body)
        assert "fixture-key" in (sent.headers.get("x-api-key") or sent.headers["authorization"])


async def test_mcp_registration_dispatches_via_native_runtime_and_skill_catalog(tmp_path, home):
    system = SkillCatalog(
        skills=[
            SkillMetadata(
                name="Review",
                description="review code",
                location=str(tmp_path / "skills" / "review" / "SKILL.md"),
            )
        ]
    )
    assert available_skills(system) == (
        SkillPackage("Review", "review code", str(tmp_path / "skills" / "review" / "SKILL.md")),
    )
    invoked = []

    async def remote(server, name, invocation, context):
        invoked.append((server, name, invocation.arguments))
        return ToolResult(
            tool_call_id=invocation.tool_call_id, tool_name=invocation.tool_name, content="found"
        )

    registry = ToolRegistry()
    tool = adapt_mcp_tool(
        MCPServerConfig(server_id="local", name="Local", command="fixture", permission_mode="auto"),
        MCPRemoteTool(
            name="find", input_schema={"type": "object"}, annotations={"readOnlyHint": True}
        ),
        remote,
    )
    registry.register(tool)
    runtime = EngineTools(registry, lambda session, tool: tool.permission_mode)
    name = tool.definition.name
    with home(Script([tool_call(name), StreamChunk("done")], reply()), runtime) as h:
        h.host.tools = runtime.definitions()
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "find"}))
        run = await h.engine.serve_one()
        assert run.status == "completed", run.error
        assert invoked == [("local", "find", {})]
        assert (
            h.store.query.list_messages(sid).messages[-2].content[0]["result"]["content"] == "found"
        )
