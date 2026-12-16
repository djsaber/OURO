"""Select available search backends and register built-in tools."""

from __future__ import annotations

import shutil
from collections.abc import Callable

from ouro.tools.base import Tool, ToolDefinition, ToolExecutionContext, ToolInvocation, ToolResult
from ouro.tools.builtin.common import result_schema, tool_parameters
from ouro.tools.builtin.search.glob import (
    GLOB_DESCRIPTION,
    _directory_arg,
    _glob,
    _GlobArguments,
    _native_glob,
)
from ouro.tools.builtin.search.grep import GREP_DESCRIPTION, _grep, _GrepArguments
from ouro.tools.builtin.search.ripgrep import _execute_ripgrep, _RipgrepArguments


def detect_ripgrep(
    *,
    resolve_executable: Callable[[str], str | None] | None = None,
) -> str | None:
    return (resolve_executable or shutil.which)("rg")


def builtin_search_tools() -> list[Tool]:
    executable = detect_ripgrep()
    return [builtin_glob_tool(executable), builtin_grep_tool(executable)]


def builtin_glob_tool(executable: str | None) -> Tool:
    async def execute(invocation: ToolInvocation, context: ToolExecutionContext) -> ToolResult:
        arguments = _GlobArguments.model_validate(invocation.arguments)
        root = _directory_arg(arguments.path, context)
        assert executable is not None
        return await _native_glob(executable, invocation, context, arguments, root)

    return Tool(
        definition=ToolDefinition(
            name="Glob",
            description=GLOB_DESCRIPTION,
            parameters_schema=tool_parameters(_GlobArguments),
            result_schema=result_schema(
                kind="string",
                root="string",
                pattern="string",
                matches={
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Paths relative to root, newest first",
                },
                total="integer",
                truncated="boolean",
            ),
            permission_mode="auto",
            effect="read_only",
            batch_behavior="parallel",
        ),
        handler=execute if executable is not None else _glob,
    )


def builtin_grep_tool(executable: str | None) -> Tool:
    if executable is not None:
        return builtin_ripgrep_tool(executable)
    return Tool(
        definition=ToolDefinition(
            name="Grep",
            description=GREP_DESCRIPTION,
            parameters_schema=tool_parameters(_GrepArguments),
            result_schema=result_schema(
                kind="string",
                mode="string",
                files={
                    "type": "array",
                    "items": {
                        "oneOf": [{"type": "string"}, result_schema(path="string", count="integer")]
                    },
                },
                matches={
                    "type": "array",
                    "items": result_schema(path="string", line="integer", text="string"),
                },
                total="integer",
                total_files="integer",
                truncated="boolean",
            ),
            permission_mode="auto",
            effect="read_only",
            batch_behavior="parallel",
        ),
        handler=_grep,
    )


def builtin_ripgrep_tool(executable: str) -> Tool:
    async def execute(invocation: ToolInvocation, context: ToolExecutionContext) -> ToolResult:
        arguments = _RipgrepArguments.model_validate(invocation.arguments)
        return await _execute_ripgrep(executable, arguments, invocation, context)

    return Tool(
        definition=ToolDefinition(
            name="Grep",
            description=(
                "Search file contents with ripgrep's binary detection. Includes hidden files. "
                "Skips .env, .env.* "
                "and files over 32 MiB. Directory searches skip symlinks and VCS metadata. "
                "Narrow truncated searches."
            ),
            parameters_schema=tool_parameters(_RipgrepArguments),
            result_schema=result_schema(
                kind="string",
                backend={"const": "ripgrep"},
                mode="string",
                stdout="string",
                stderr="string",
                returncode={"type": ["integer", "null"]},
                stdout_truncated="boolean",
                stderr_truncated="boolean",
                timed_out="boolean",
            ),
            permission_mode="auto",
            effect="read_only",
            batch_behavior="parallel",
            metadata={"grep_backend": "ripgrep"},
        ),
        handler=execute,
    )
