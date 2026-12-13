"""Publish validated native and MCP tools as complete catalog revisions."""

from collections.abc import Iterable
from copy import deepcopy
from dataclasses import replace

from ouro.kernel.delegation import AGENT_CONTROL_TOOL_NAMES
from ouro.tools.base import Tool, ToolDefinition
from ouro.tools.schema import validate_tool_definition


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}
        self.revision = 0

    def register(self, tool: Tool) -> None:
        self.replace((), (tool,))

    def replace(self, previous_names: Iterable[str], tools: Iterable[Tool]) -> None:
        removed = set(previous_names)
        updated = {name: tool for name, tool in self._tools.items() if name not in removed}
        for tool in tools:
            definition = tool.definition
            name = definition.name
            if name in updated:
                raise ValueError(f"tool already registered: {name}")
            if name in AGENT_CONTROL_TOOL_NAMES:
                raise ValueError(f"tool name is reserved for OURO Agent control: {name}")
            if definition.resumable != (tool.resume_handler is not None):
                raise ValueError(f"tool resumable contract does not match resume handler: {name}")
            if definition.supports_unattended and not definition.resumable:
                raise ValueError("unattended tool input handling requires a resumable tool")
            validate_tool_definition(definition)
            identity = definition.identity or f"ouro.host/tools/{name}"
            registered = replace(deepcopy(definition), identity=identity)
            updated[name] = replace(tool, definition=registered)
        self._tools = updated
        self.revision += 1

    def unregister(self, names: Iterable[str]) -> None:
        self.replace(names, ())

    def get(self, name: str) -> Tool:
        try:
            return self._tools[name]
        except KeyError as exc:
            raise KeyError(f"unknown tool: {name}") from exc

    def definitions(self) -> list[ToolDefinition]:
        return [tool.definition for tool in self._tools.values()]

    def names(self) -> list[str]:
        return sorted(self._tools)
