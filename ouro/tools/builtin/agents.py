from __future__ import annotations

from typing import Any

from ouro.core.agents import AgentCatalogSnapshot, AgentControlRequest
from ouro.core.tools import ToolInvocation
from ouro.tools.base import Tool, ToolDefinition, ToolExecutionContext


def agent_control_tools(catalog: AgentCatalogSnapshot) -> tuple[Tool, ...]:
    """Project one decision-bound Agent catalog into product-owned tools."""

    options = [
        {
            "const": entry.definition.agent_id,
            "title": entry.definition.name,
            "description": entry.definition.description,
        }
        for entry in catalog.entries
        if entry.available
    ]
    metadata: dict[str, object] = {"ouro_agent_control": True}
    controls = (
        Tool(
            definition=ToolDefinition(
                name="SendAgentMessage",
                description=(
                    "Guide an existing subagent or give it follow-up work. Results arrive "
                    "automatically."
                ),
                parameters_schema={
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "type": "object",
                    "properties": {
                        "delegation_id": {
                            "type": "string",
                            "minLength": 1,
                            "description": "delegation_id returned for this subagent.",
                        },
                        "message": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 20_000,
                            "description": "New instructions, constraints or evidence.",
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["steer", "follow_up"],
                            "default": "steer",
                            "description": (
                                "steer guides the next step. follow_up waits for current work "
                                "to finish. Either starts work when idle."
                            ),
                        },
                    },
                    "required": ["delegation_id", "message"],
                    "additionalProperties": False,
                },
                effect="state_changing",
                metadata=metadata,
            ),
            handler=_send,
        ),
        Tool(
            definition=ToolDefinition(
                name="InterruptAgent",
                description=(
                    "Stop an active subagent when guidance is insufficient. Its history "
                    "remains available for follow-up. A finished result may still arrive."
                ),
                parameters_schema={
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "type": "object",
                    "properties": {
                        "delegation_id": {
                            "type": "string",
                            "minLength": 1,
                            "description": "delegation_id returned for the active subagent.",
                        },
                        "reason": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 500,
                            "description": "Why work should stop.",
                        },
                    },
                    "required": ["delegation_id"],
                    "additionalProperties": False,
                },
                effect="state_changing",
                metadata=metadata,
            ),
            handler=_interrupt,
        ),
    )
    if not options:
        return controls
    return (_spawn_control_tool(catalog, options, metadata), *controls)


def _spawn_control_tool(
    catalog: AgentCatalogSnapshot,
    options: list[dict[str, str]],
    metadata: dict[str, object],
) -> Tool:
    default_mode = "async" if "async" in catalog.spawn_policy.allowed_execution_modes else "sync"
    spawn_schema: dict[str, Any] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "agent_id": {
                "oneOf": options,
                "description": "Choose by capability.",
            },
            "task": {
                "type": "string",
                "minLength": 1,
                "maxLength": 20_000,
                "description": (
                    "Self-contained objective, context, constraints, deliverable and checks. "
                    "The subagent cannot see this conversation."
                ),
            },
            "description": {
                "type": "string",
                "minLength": 1,
                "maxLength": 500,
                "description": "Distinctive 3-5 word task label.",
            },
            "nickname": {
                "type": "string",
                "minLength": 1,
                "maxLength": 80,
                "description": "Short name for this subagent.",
            },
            "execution_mode": {
                "type": "string",
                "enum": list(catalog.spawn_policy.allowed_execution_modes),
                "default": default_mode,
                "description": (
                    "sync waits for the result. async returns a delegation_id immediately and "
                    "delivers the result later."
                ),
            },
            "resource_refs": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "maxItems": 16,
                "uniqueItems": True,
                "description": (
                    "IDs of needed attachments from earlier results. File paths are invalid."
                ),
            },
        },
        "required": ["agent_id", "task", "description"],
        "additionalProperties": False,
    }
    return Tool(
        definition=ToolDefinition(
            name="SpawnAgent",
            display_name="派遣子智能体",
            description=(
                "Delegate a bounded task to a listed agent_id when parallel work or specialist "
                "skills help. Subagents share workspace files, so assign separate edits. They "
                "cannot delegate further."
            ),
            parameters_schema=spawn_schema,
            effect="state_changing",
            metadata=metadata,
        ),
        handler=lambda invocation, _: _spawn(invocation, default_mode),
    )


def _spawn(invocation: ToolInvocation, default_mode: str) -> AgentControlRequest:
    arguments = invocation.arguments
    return AgentControlRequest(
        action="spawn",
        agent_id=str(arguments["agent_id"]),
        task=str(arguments["task"]),
        description=str(arguments["description"]),
        nickname=_optional_string(arguments.get("nickname")),
        execution_mode=arguments.get("execution_mode", default_mode),
        resource_refs=tuple(str(item) for item in arguments.get("resource_refs", ())),
    )


def _send(invocation: ToolInvocation, context: ToolExecutionContext) -> AgentControlRequest:
    arguments = invocation.arguments
    return AgentControlRequest(
        action="send",
        delegation_id=str(arguments["delegation_id"]),
        message=str(arguments["message"]),
        input_mode=arguments.get("mode", "steer"),
    )


def _interrupt(invocation: ToolInvocation, context: ToolExecutionContext) -> AgentControlRequest:
    arguments = invocation.arguments
    return AgentControlRequest(
        action="interrupt",
        delegation_id=str(arguments["delegation_id"]),
        reason=_optional_string(arguments.get("reason")),
    )


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


__all__ = ["agent_control_tools"]
