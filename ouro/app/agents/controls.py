import json
from collections.abc import Mapping
from typing import Literal, cast

from ouro.kernel.delegation import AgentDefinition, SpawnPolicy
from ouro.kernel.ports.storage import message_text
from ouro.kernel.ports.tools import ToolWait
from ouro.kernel.session import SessionSnapshot
from ouro.kernel.tool import ToolCallRecord, ToolDefinition, ToolOutcomeRecord
from ouro.kernel.values import Json, JsonObject

from .delegation import Agents


class AgentTools:
    def __init__(
        self,
        agents: Agents,
        catalog: Mapping[str, ToolDefinition],
    ) -> None:
        self.agents = agents
        self.catalog = catalog

    def permission(
        self, session: SessionSnapshot, call: ToolCallRecord, definition: ToolDefinition
    ) -> Literal["auto", "approval", "deny"]:
        return self.agents.permission(session, definition)

    async def invoke(
        self, session: SessionSnapshot, call: ToolCallRecord, *, answer: JsonObject | None
    ) -> ToolOutcomeRecord | ToolWait:
        parent = session.meta.session_id
        if call.tool_name == "SpawnAgent":
            delegation = (call.interaction or {}).get("delegation_id")
            link = (
                self.agents.owned(parent, delegation)
                if isinstance(delegation, str)
                else self.agents.spawn(session, call, self.catalog)
            )
            if link.execution_mode == "sync" and link.status in {"running", "requested"}:
                return ToolWait("waiting_child", {"delegation_id": link.delegation_id})
            handle: JsonObject = {
                "delegation_id": link.delegation_id,
                "agent_id": link.definition["agent_id"],
                "agent_name": link.definition["name"],
                "session_id": link.child_session_id,
                "status": "aborted" if link.status == "cancelled" else link.status,
            }
            structured: JsonObject = {"handle": handle}
            content = handle.copy()
            refs: Json = []
            if link.execution_mode == "sync" and link.result and link.child_session_id:
                terminal = link.result
                refs = terminal["resource_refs"]
                content["result"] = message_text(
                    self.agents.query,
                    link.child_session_id,
                    cast(str | None, terminal["result_message_id"]),
                )
                if refs:
                    content["resource_refs"] = refs
                if terminal["error"]:
                    content["error"] = terminal["error"]
                structured["result"] = {
                    "terminal_status": handle["status"],
                    **{
                        key: terminal[key]
                        for key in ("result_message_id", "resource_refs", "usage", "error")
                    },
                }
            result: JsonObject = {
                "content": json.dumps(content, ensure_ascii=False),
                "structured": structured,
                "resource_refs": refs,
            }
            return ToolOutcomeRecord(
                call.batch_id,
                call.tool_call_id,
                call.attempt,
                result,
                link.status in {"failed", "cancelled"},
            )
        else:
            delegation_id = str(call.arguments["delegation_id"])
            if call.tool_name == "SendAgentMessage":
                self.agents.send(
                    parent,
                    delegation_id,
                    str(call.arguments["message"]),
                    steer=call.arguments.get("mode", "steer") == "steer",
                    input_id=f"{call.batch_id}/{call.tool_call_id}",
                )
            else:
                self.agents.interrupt(
                    parent, delegation_id, cast(str | None, call.arguments.get("reason"))
                )
            result = {"delegation_id": delegation_id}
        return ToolOutcomeRecord(call.batch_id, call.tool_call_id, call.attempt, result)


def control_tools(
    definitions: Mapping[str, AgentDefinition], policy: SpawnPolicy
) -> dict[str, ToolDefinition]:
    options = [
        {"const": key, "title": entry["name"], "description": entry["description"]}
        for key, entry in definitions.items()
        if policy.allows_agent(key)
    ]
    return {
        name: ToolDefinition(
            name,
            description,
            {
                "type": "object",
                "properties": cast(Json, properties),
                "required": cast(Json, required),
                "additionalProperties": False,
            },
            effect="state_changing",
            identity=f"ouro.host/tools/{name}",
        )
        for name, description, properties, required in (
            (
                "SpawnAgent",
                "Delegate a task to the child identified by agent_id",
                {
                    "agent_id": {"oneOf": options},
                    "task": {"type": "string"},
                    "description": {"type": "string"},
                    "resource_refs": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": 16,
                        "uniqueItems": True,
                    },
                    "execution_mode": {
                        "type": "string",
                        "enum": list(policy.allowed_execution_modes),
                        "default": policy.default_execution_mode,
                    },
                },
                ["agent_id", "task"],
            ),
            (
                "SendAgentMessage",
                "Send input to an owned child",
                {
                    "delegation_id": {"type": "string"},
                    "message": {"type": "string"},
                    "mode": {"enum": ["steer", "follow_up"]},
                },
                ["delegation_id", "message"],
            ),
            (
                "InterruptAgent",
                "Interrupt an owned child",
                {"delegation_id": {"type": "string"}, "reason": {"type": "string"}},
                ["delegation_id"],
            ),
        )
        if name != "SpawnAgent" or options
    }
