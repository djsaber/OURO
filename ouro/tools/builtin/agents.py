"""Built-in Agent controls for the current set of available child profiles."""

from collections.abc import Mapping

from ouro.kernel.delegation import (
    MAX_DELEGATION_RESOURCES,
    AgentDefinition,
    SpawnPolicy,
)
from ouro.kernel.host_tools import (
    INTERRUPT_AGENT,
    SEND_AGENT_MESSAGE,
    SPAWN_AGENT,
    host_tool_identity,
)
from ouro.kernel.tool import ToolDefinition
from ouro.kernel.values import Json, JsonObject


def builtin_agent_tool_definitions(
    definitions: Mapping[str, AgentDefinition], policy: SpawnPolicy
) -> dict[str, ToolDefinition]:
    tools = {}

    def add(
        name: str,
        description: str,
        properties: JsonObject,
        required: list[Json],
        *,
        ptc_by_default: bool = True,
    ) -> None:
        tools[name] = ToolDefinition(
            name,
            description,
            {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
            effect="control",
            controls_agents=True,
            identity=host_tool_identity(name),
            ptc_by_default=ptc_by_default,
        )

    options: list[Json] = [
        {"const": key, "title": entry["name"], "description": entry["description"]}
        for key, entry in definitions.items()
        if policy.allows_agent(key)
    ]
    if options:
        add(
            SPAWN_AGENT,
            "Delegate to the child selected by agent_id. Give it a self-contained task, "
            "deliverable and acceptance criteria. Sync waits for the result. Async returns "
            "a handle and delivers the result later.",
            {
                "agent_id": {"oneOf": options},
                "task": {"type": "string"},
                "description": {"type": "string"},
                "resource_refs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": MAX_DELEGATION_RESOURCES,
                    "uniqueItems": True,
                },
                "execution_mode": {
                    "type": "string",
                    "enum": list(policy.allowed_execution_modes),
                    "default": policy.default_execution_mode,
                },
            },
            ["agent_id", "task"],
            ptc_by_default=False,
        )

    # Existing children remain addressable after their profiles are disabled.
    add(
        SEND_AGENT_MESSAGE,
        "Send input to an owned child",
        {
            "delegation_id": {"type": "string"},
            "message": {"type": "string"},
            "mode": {"enum": ["steer", "follow_up"]},
        },
        ["delegation_id", "message"],
    )
    add(
        INTERRUPT_AGENT,
        "Interrupt an owned child",
        {"delegation_id": {"type": "string"}, "reason": {"type": "string"}},
        ["delegation_id"],
    )
    return tools
