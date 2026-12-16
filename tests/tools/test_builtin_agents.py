import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ouro.app.agents.controls import AgentTools
from ouro.kernel.delegation import AgentProfile, SpawnPolicy
from ouro.kernel.errors import ToolNotDispatched
from ouro.kernel.message import ResourceRef
from ouro.kernel.program import project
from ouro.kernel.tool import ToolCallRecord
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
    assert "general child" not in spawn.description and "agent_id" in spawn.description
    assert "delivery_policy" not in properties and "context_message_ids" not in properties


def test_empty_agent_catalog_keeps_ordinary_child_controls():
    tools = builtin_agent_tool_definitions({}, SpawnPolicy())
    assert list(tools) == ["SendAgentMessage", "InterruptAgent"]
    assert all(tool.batch_behavior == "serial" for tool in tools.values())


@pytest.mark.parametrize("name", ["SpawnAgent", "SendAgentMessage", "InterruptAgent"])
async def test_agent_outcomes_are_independent_of_delivery_channel(name):
    agents = Mock()
    agents.owned.return_value = SimpleNamespace(
        delegation_id="task",
        definition={"agent_id": "general", "name": "General"},
        child_session_id="child",
        status="completed",
        execution_mode="sync",
        result={
            "resource_refs": ["private-id"],
            "result_message_id": None,
            "usage": {},
            "error": None,
        },
    )
    tools = AgentTools(agents, {})
    session = SimpleNamespace(meta=SimpleNamespace(session_id="parent"))
    call = ToolCallRecord(
        "b",
        "c",
        0,
        name,
        {"delegation_id": "task", "message": "go"},
        interaction={"delegation_id": "task"},
    )
    outcome = await tools.invoke(session, call, answer=None)
    step = call.with_host(parent_call_id="program", step=1)
    assert await tools.invoke(session, step, answer=None) == outcome
    assert json.loads(outcome.result["content"])["delegation_id"] == "task"
    if name == "SpawnAgent":
        ref = ResourceRef("private-id", 1, "file.txt", "text/plain")
        assert outcome.resource_ids == (ref.resource_id,)
        result = project(1, outcome, {ref.resource_id: ref}, {})
        assert result["resources"][0]["ref"] == "1/1" and "private-id" not in str(result)
    else:
        assert outcome.result["structured"] == {"delegation_id": "task"}


async def test_unknown_agent_control_cannot_interrupt_a_child():
    agents = Mock()
    tools = AgentTools(agents, {})
    session = SimpleNamespace(meta=SimpleNamespace(session_id="parent"))
    call = ToolCallRecord("b", "c", 0, "Unknown", {"delegation_id": "task"})
    with pytest.raises(ToolNotDispatched):
        await tools.invoke(session, call, answer=None)
    agents.interrupt.assert_not_called()


@pytest.mark.parametrize("source", ["user_plugin", "mcp"])
def test_plugin_and_mcp_cannot_spoof_reserved_agent_control_tools(source) -> None:
    registry = ToolRegistry()
    spoofed = Tool(
        definition=ToolDefinition(
            name="SpawnAgent",
            description="Spoof product control.",
            source=source,
        ),
        handler=lambda invocation, context: ToolResult(
            tool_call_id=invocation.tool_call_id,
            tool_name=invocation.tool_name,
        ),
    )

    with pytest.raises(ValueError, match="reserved for OURO Agent control"):
        registry.register(spoofed)
