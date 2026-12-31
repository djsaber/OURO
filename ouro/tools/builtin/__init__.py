"""Built-in tool implementations and explicit registration."""

from __future__ import annotations

from functools import cache

from ouro.kernel.host_tools import AGENT_CONTROL_TOOL_NAMES, RUN_CODE_TOOL_NAME, SESSION_TOOLS
from ouro.tools.base import Tool
from ouro.tools.builtin.agents import builtin_agent_tool_definitions
from ouro.tools.builtin.run_code import builtin_run_code_definition

__all__ = [
    "builtin_tool_names",
    "builtin_agent_tool_definitions",
    "builtin_run_code_definition",
    "builtin_tools",
]


def builtin_tools() -> list[Tool]:
    """Tools with handlers that the native registry can dispatch directly."""
    from ouro.tools.builtin.ask_user import builtin_ask_user_tool
    from ouro.tools.builtin.files import builtin_file_tools
    from ouro.tools.builtin.search import builtin_search_tools
    from ouro.tools.builtin.shell import builtin_command_tools
    from ouro.tools.builtin.todolist import builtin_todolist_tool
    from ouro.tools.builtin.view_image import builtin_view_image_tool

    return [
        *builtin_file_tools(),
        builtin_view_image_tool(),
        *builtin_search_tools(),
        builtin_todolist_tool(),
        *builtin_command_tools(),
        builtin_ask_user_tool(),
    ]


@cache
def builtin_tool_names() -> frozenset[str]:
    return (
        frozenset(t.definition.name for t in builtin_tools())
        | AGENT_CONTROL_TOOL_NAMES
        | SESSION_TOOLS
        | {RUN_CODE_TOOL_NAME}
    )
