"""Publish validated native and MCP tools as complete catalog revisions."""

from collections.abc import Iterable
from copy import deepcopy
from dataclasses import replace
from typing import Self

from ouro.kernel.host_tools import host_tool_identity, require_unreserved_tool_name
from ouro.tools.base import Tool, ToolDefinition
from ouro.tools.schema import validate_tool_definition


class ToolRegistry:
    def __init__(self, *, owner_id: str | None = None) -> None:
        self._tools: dict[str, Tool] = {}
        self.revision = 0
        self._owner_id = owner_id

    @classmethod
    def with_builtins(cls) -> Self:
        """Packaged schemas are checked in tests. All incoming definitions go through replace."""
        from ouro.tools.builtin import builtin_tools

        registry = cls()
        registry._replace((), builtin_tools(), check_schemas=False)
        return registry

    def register(self, tool: Tool) -> None:
        self.replace((), (tool,))

    def replace(self, previous_names: Iterable[str], tools: Iterable[Tool]) -> None:
        self._replace(previous_names, tools, check_schemas=True)

    def _replace(
        self, previous_names: Iterable[str], tools: Iterable[Tool], *, check_schemas: bool
    ) -> None:
        removed = set(previous_names)
        updated = {name: tool for name, tool in self._tools.items() if name not in removed}
        for tool in tools:
            definition = tool.definition
            name = definition.name
            if name in updated:
                raise ValueError(f"tool already registered: {name}")
            require_unreserved_tool_name(name)
            if definition.resumable != (tool.resume_handler is not None):
                raise ValueError(f"tool resumable contract does not match resume handler: {name}")
            if definition.supports_unattended and not definition.resumable:
                raise ValueError("unattended tool input handling requires a resumable tool")
            if check_schemas:
                validate_tool_definition(definition)
            owner_id: str | None
            if self._owner_id is not None:
                identity = definition.identity or f"{self._owner_id}:{name}"
                owner_id = self._owner_id
            else:
                identity = definition.identity or host_tool_identity(name)
                owner_id = definition.owner_id
            registered = replace(deepcopy(definition), identity=identity, owner_id=owner_id)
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
