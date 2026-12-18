"""Stateless validation and rendering of a supplied todo list."""

from __future__ import annotations

from typing import Literal

from pydantic import ConfigDict, Field

from ouro.tools.base import Tool, ToolDefinition, ToolExecutionContext, ToolInvocation, ToolResult
from ouro.tools.builtin.common import BuiltinArguments, _tool_result, result_schema, tool_parameters

TODOLIST_DESCRIPTION = (
    "Show progress on multi-step work. Mark verified outcomes done and keep blocked items open."
)


TodoStatus = Literal["pending", "in_progress", "done"]


class TodoItem(BuiltinArguments):
    model_config = ConfigDict(frozen=True)

    title: str = Field(min_length=1, description="A verifiable task or deliverable.")
    status: TodoStatus

    def to_json(self) -> dict[str, object]:
        return {"title": self.title, "status": self.status}


class _TodoListArguments(BuiltinArguments):
    todos: list[TodoItem] = Field(
        description="Full current list each time. [] displays an empty list.",
    )


def builtin_todolist_tool() -> Tool:
    return Tool(
        definition=ToolDefinition(
            name="TodoList",
            description=TODOLIST_DESCRIPTION,
            parameters_schema=tool_parameters(_TodoListArguments),
            result_schema=result_schema(todos={"type": "array", "items": {"type": "object"}}),
            permission_mode="auto",
            effect="read_only",
            ptc_by_default=False,
        ),
        handler=_todolist,
    )


def _todolist(
    invocation: ToolInvocation,
    context: ToolExecutionContext,
) -> ToolResult:
    arguments = _TodoListArguments.model_validate(invocation.arguments)
    todos = arguments.todos
    content = _render_todos(todos) if todos else "Todo list is empty."
    return _tool_result(
        invocation,
        content=content,
        structured={"todos": [item.to_json() for item in todos]},
    )


def _render_todos(todos: list[TodoItem]) -> str:
    lines = "\n".join(f"  [{item.status}] {item.title}" for item in todos)
    return f"Current todo list:\n{lines}"


__all__ = [
    "TODOLIST_DESCRIPTION",
    "TodoItem",
    "TodoStatus",
    "builtin_todolist_tool",
]
