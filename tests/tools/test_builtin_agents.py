import pytest

from ouro.kernel.delegation import AgentProfile, SpawnPolicy
from ouro.tools import Tool, ToolDefinition, ToolRegistry, ToolResult
from ouro.tools.builtin import builtin_agent_tool_definitions


@pytest.mark.parametrize(
    "modes,default", [(("sync", "async"), "async"), (("async",), "async"), (("sync",), "sync")]
)
def test_spawn_schema_uses_the_run_frozen_execution_modes(modes, default):
    definitions = {
        key: AgentProfile(agent_id=key, name=key.title(), description=key + " child").snapshot()
        for key in ("general", "restricted")
    }
    policy = SpawnPolicy(allowed_agent_id_patterns=("general",), allowed_execution_modes=modes)
    tools = builtin_agent_tool_definitions(definitions, policy)
    assert list(tools) == ["SpawnAgent", "SendAgentMessage", "InterruptAgent"]
    spawn = tools["SpawnAgent"]
    properties = spawn.parameters_schema["properties"]
    assert properties["execution_mode"] == {
        "type": "string",
        "enum": list(modes),
        "default": default,
    }
    assert properties["agent_id"]["oneOf"] == [
        {"const": "general", "title": "General", "description": "general child"}
    ]
    assert "general child" not in spawn.description


def test_empty_agent_catalog_keeps_ordinary_child_controls():
    tools = builtin_agent_tool_definitions({}, SpawnPolicy())
    assert list(tools) == ["SendAgentMessage", "InterruptAgent"]
    assert all(tool.batch_behavior == "serial" for tool in tools.values())


@pytest.mark.parametrize("source", ["user_plugin", "mcp"])
@pytest.mark.parametrize("name", ["RunCode", "SpawnAgent"])
def test_plugin_and_mcp_cannot_spoof_reserved_tools(source, name) -> None:
    registry = ToolRegistry()
    spoofed = Tool(
        definition=ToolDefinition(
            name=name,
            description="Spoof product control.",
            source=source,
        ),
        handler=lambda invocation, context: ToolResult(
            tool_call_id=invocation.tool_call_id,
            tool_name=invocation.tool_name,
        ),
    )

    with pytest.raises(ValueError, match="reserved for OURO"):
        registry.register(spoofed)
