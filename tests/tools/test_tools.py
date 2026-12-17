import asyncio
import threading
from pathlib import Path

import pytest

from ouro.tools import (
    Tool,
    ToolDefinition,
    ToolExecutionContext,
    ToolInvocation,
    ToolRegistry,
    ToolResult,
    builtin_tools,
)
from ouro.tools.builtin import builtin_run_code_definition
from ouro.tools.builtin.shell import detect_command_shell
from ouro.tools.engine import invoke_native
from ouro.tools.schema import tool_argument_error


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    for tool in builtin_tools():
        registry.register(tool)
    return registry


@pytest.mark.parametrize("executable", [None, "rg"])
def test_packaged_tool_schemas_pass_external_registration(monkeypatch, executable):
    monkeypatch.setattr("ouro.tools.builtin.search.registration.detect_ripgrep", lambda: executable)
    packaged = ToolRegistry.with_builtins()
    validated = _registry()
    assert packaged.definitions() == validated.definitions()


def test_run_code_is_exclusive_and_only_available_through_program_admission():
    entry = builtin_run_code_definition()
    assert entry.source == "builtin" and entry.batch_behavior == "exclusive"
    assert not entry.ptc_by_default
    assert entry.name not in _registry().names()
    assert tool_argument_error(entry, {"code": 'return {"value": 1}'}) is None
    for arguments in ({}, {"code": 1}, {"code": "pass", "tools": []}):
        assert tool_argument_error(entry, arguments)


@pytest.mark.asyncio
async def test_read_runs_automatically(tmp_path) -> None:
    target = tmp_path / "note.txt"
    target.write_text("hello", encoding="utf-8")

    outcome = await invoke_native(
        _registry(),
        ToolInvocation(
            session_id="ses_1",
            run_id="run_1",
            tool_name="Read",
            arguments={"path": str(target)},
        ),
    )

    assert _registry().get("Read").definition.permission_mode == "auto"
    assert isinstance(outcome, ToolResult)
    assert outcome.content == "1\thello"


@pytest.mark.asyncio
async def test_relative_file_path_resolves_against_workspace(tmp_path) -> None:
    target = tmp_path / "note.txt"
    target.write_text("workspace content", encoding="utf-8")

    outcome = await invoke_native(
        _registry(),
        ToolInvocation(
            session_id="ses_1",
            run_id="run_1",
            tool_name="Read",
            arguments={"path": "note.txt"},
        ),
        context=ToolExecutionContext(workspace=tmp_path),
    )

    assert isinstance(outcome, ToolResult)
    assert outcome.content == "1\tworkspace content"
    assert outcome.structured["path"] == str(target.resolve())


@pytest.mark.asyncio
async def test_read_resolves_symlink_to_external_file(tmp_path, make_symlink) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    link = workspace / "link.txt"
    make_symlink(link, outside)

    outcome = await invoke_native(
        _registry(),
        ToolInvocation(
            session_id="ses_1",
            run_id="run_1",
            tool_name="Read",
            arguments={"path": "link.txt"},
        ),
        context=ToolExecutionContext(workspace=workspace),
    )

    assert isinstance(outcome, ToolResult)
    assert not outcome.is_error
    assert outcome.content == "1\tsecret"


@pytest.mark.asyncio
async def test_tool_output_is_truncated_at_executor_boundary() -> None:
    registry = ToolRegistry()
    registry.register(
        Tool(
            definition=ToolDefinition(name="Verbose", description="verbose"),
            handler=lambda invocation, context: ToolResult(
                tool_call_id=invocation.tool_call_id,
                tool_name=invocation.tool_name,
                content="x" * 200,
            ),
        )
    )

    outcome = await invoke_native(
        registry,
        ToolInvocation(session_id="ses_1", run_id="run_1", tool_name="Verbose"),
        context=ToolExecutionContext(max_output_chars=80),
    )

    assert isinstance(outcome, ToolResult)
    assert len(outcome.content) == 80
    assert "tool output truncated" in outcome.content
    assert outcome.metadata["output_truncated"] is True


@pytest.mark.asyncio
async def test_command_shell_accepts_working_directory_outside_workspace(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    shell = detect_command_shell()
    assert shell is not None
    command = {
        "powershell": "(Get-Location).ProviderPath",
        "windows_powershell": "(Get-Location).ProviderPath",
        "cmd": "cd",
    }.get(shell.kind, "pwd")

    outcome = await invoke_native(
        _registry(),
        ToolInvocation(
            session_id="ses_1",
            run_id="run_1",
            tool_name=shell.tool_name,
            arguments={"command": command, "cwd": str(tmp_path)},
        ),
        context=ToolExecutionContext(workspace=workspace),
    )

    assert isinstance(outcome, ToolResult)
    assert not outcome.is_error
    assert Path(outcome.structured["stdout"].strip()).resolve() == tmp_path.resolve()


@pytest.mark.asyncio
async def test_sync_tool_handler_does_not_block_the_event_loop() -> None:
    registry = ToolRegistry()
    entered = threading.Event()
    release = threading.Event()
    handler_threads: list[int] = []

    def blocking_handler(invocation: ToolInvocation, context) -> ToolResult:
        handler_threads.append(threading.get_ident())
        entered.set()
        release.wait()
        return ToolResult(
            tool_call_id=invocation.tool_call_id,
            tool_name=invocation.tool_name,
            content="done",
        )

    registry.register(
        Tool(
            definition=ToolDefinition(name="Blocking", description="Blocks synchronously."),
            handler=blocking_handler,
        )
    )
    watchdog = threading.Timer(1, release.set)
    watchdog.start()
    event_loop_thread = threading.get_ident()
    execution = asyncio.create_task(
        invoke_native(
            registry, ToolInvocation(session_id="ses_1", run_id="run_1", tool_name="Blocking")
        )
    )

    try:
        handler_entered = await asyncio.to_thread(entered.wait, 2)
        event_loop_remained_responsive = not execution.done()
    finally:
        release.set()
        watchdog.cancel()
    outcome = await execution

    assert handler_entered is True
    assert event_loop_remained_responsive is True
    assert handler_threads != [event_loop_thread]
    assert isinstance(outcome, ToolResult)
    assert outcome.content == "done"


def test_registry_rejects_invalid_tool_schema() -> None:
    registry = ToolRegistry.with_builtins()
    original = registry.definitions()
    revision = registry.revision
    tool = Tool(
        definition=ToolDefinition(
            name="Broken",
            description="Invalid schema.",
            parameters_schema={"type": "not-a-json-schema-type"},
        ),
        handler=lambda invocation, context: ToolResult(
            tool_call_id=invocation.tool_call_id,
            tool_name=invocation.tool_name,
        ),
    )

    with pytest.raises(ValueError, match="invalid parameters_schema for tool Broken"):
        registry.register(tool)
    with pytest.raises(ValueError, match="invalid parameters_schema for tool Broken"):
        registry.replace(("Read",), (tool,))
    assert registry.definitions() == original
    assert registry.revision == revision


def test_registry_replacement_is_atomic_when_new_contribution_conflicts() -> None:
    registry = ToolRegistry()

    def handler(invocation: ToolInvocation, context) -> ToolResult:
        return ToolResult(
            tool_call_id=invocation.tool_call_id,
            tool_name=invocation.tool_name,
        )

    registry.register(
        Tool(definition=ToolDefinition(name="owned", description="Owned"), handler=handler)
    )
    registry.register(
        Tool(definition=ToolDefinition(name="other", description="Other"), handler=handler)
    )

    with pytest.raises(ValueError, match="already registered"):
        registry.replace(
            ("owned",),
            (
                Tool(
                    definition=ToolDefinition(name="other", description="Conflict"),
                    handler=handler,
                ),
            ),
        )

    assert registry.names() == ["other", "owned"]
