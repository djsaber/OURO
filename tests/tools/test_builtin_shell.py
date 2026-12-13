import asyncio
import os
import shlex
import subprocess
import sys
from asyncio import create_task, sleep
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock, Mock

import pytest

from ouro.kernel.cancellation import AbortSignal
from ouro.tools import (
    ProcessResult,
    ToolExecutionAborted,
    ToolExecutionContext,
    ToolInvocation,
    ToolRegistry,
    ToolResult,
    builtin_tools,
)
from ouro.tools.builtin.shell import CommandShell, builtin_command_tool, detect_command_shell
from ouro.tools.engine import invoke_native
from ouro.tools.schema import tool_argument_error


def _resolver(commands: dict[str, str]):
    return commands.get


def _invocation(shell: CommandShell, command: str) -> ToolInvocation:
    return ToolInvocation(
        session_id="ses_1",
        run_id="run_1",
        tool_name=shell.tool_name,
        arguments={"command": command},
    )


@pytest.mark.parametrize(
    "options",
    [
        {"timeout_seconds": True},
        {"timeout_seconds": "30"},
        {"timeout_seconds": 0},
        {"timeout_seconds": -1},
        {"timeout_seconds": None},
        {"cwd": 12},
        {"cwd": ""},
    ],
)
async def test_command_rejects_invalid_options_before_starting_a_process(tmp_path, options):
    shell = CommandShell("bash", str(tmp_path / "unavailable-shell"), "Bash", "Bash")
    tool = builtin_command_tool(shell)
    invocation = _invocation(shell, "ignored")
    invocation.arguments.update(options)

    [field] = options
    error = tool_argument_error(tool.definition, invocation.arguments)
    assert error and field in error
    context = ToolExecutionContext(workspace=tmp_path)
    context.run_process = AsyncMock()
    with pytest.raises(ValueError, match=field):
        await tool.execute(invocation, context=context)
    context.run_process.assert_not_called()


def _python_command(script: str) -> str:
    arguments = [sys.executable, "-c", script]
    return subprocess.list2cmdline(arguments) if os.name == "nt" else shlex.join(arguments)


def _python_command_for_shell(shell: CommandShell, script: str) -> str:
    if shell.kind in {"powershell", "windows_powershell"}:
        executable = sys.executable.replace("'", "''")
        quoted_script = script.replace("'", "''")
        return f"& '{executable}' -c '{quoted_script}'"
    return _python_command(script)


def test_windows_prefers_pwsh_then_windows_powershell_then_cmd() -> None:
    pwsh = detect_command_shell(
        platform="win32",
        resolve_executable=_resolver(
            {
                "pwsh": "C:/PowerShell/7/pwsh.exe",
                "powershell": "C:/Windows/powershell.exe",
                "cmd": "C:/Windows/cmd.exe",
            }
        ),
        environment={},
    )
    windows_powershell = detect_command_shell(
        platform="win32",
        resolve_executable=_resolver(
            {
                "powershell": "C:/Windows/powershell.exe",
                "cmd": "C:/Windows/cmd.exe",
            }
        ),
        environment={},
    )
    command_prompt = detect_command_shell(
        platform="win32",
        resolve_executable=_resolver({"cmd": "C:/Windows/cmd.exe"}),
        environment={},
    )

    assert pwsh is not None
    assert (pwsh.kind, pwsh.tool_name) == ("powershell", "PowerShell")
    assert windows_powershell is not None
    assert (windows_powershell.kind, windows_powershell.tool_name) == (
        "windows_powershell",
        "PowerShell",
    )
    assert command_prompt is not None
    assert (command_prompt.kind, command_prompt.tool_name) == ("cmd", "CommandPrompt")
    assert command_prompt.executable == "C:/Windows/cmd.exe"


def test_posix_prefers_bash_then_portable_sh() -> None:
    bash = detect_command_shell(
        platform="linux",
        resolve_executable=_resolver({"bash": "/bin/bash", "sh": "/bin/sh"}),
    )
    posix_shell = detect_command_shell(
        platform="darwin",
        resolve_executable=_resolver({"sh": "/bin/sh"}),
    )

    assert bash is not None
    assert (bash.kind, bash.tool_name) == ("bash", "Bash")
    assert posix_shell is not None
    assert (posix_shell.kind, posix_shell.tool_name) == ("sh", "Sh")


def test_no_command_tool_is_selected_when_no_supported_shell_exists() -> None:
    assert (
        detect_command_shell(
            platform="linux",
            resolve_executable=_resolver({}),
        )
        is None
    )


def test_pending_shell_call_accepts_aliases_and_rejects_a_different_dialect():
    alias = builtin_command_tool(
        CommandShell(
            "powershell",
            "C:/Users/Test/WindowsApps/pwsh.EXE",
            "PowerShell",
            "PowerShell 7",
        )
    )
    installed = builtin_command_tool(
        CommandShell(
            "powershell",
            "C:/Program Files/PowerShell/7/pwsh.exe",
            "PowerShell",
            "PowerShell 7",
        )
    )
    legacy = builtin_command_tool(
        CommandShell(
            "windows_powershell",
            "C:/Windows/powershell.exe",
            "PowerShell",
            "Windows PowerShell",
        )
    )
    from ouro.kernel.session import (
        SessionMeta,
        SessionModeState,
        SessionSnapshot,
        SessionState,
        SessionUiMeta,
    )
    from ouro.kernel.tool import ToolCallRecord
    from ouro.kernel.values import now
    from ouro.tools.engine import EngineTools

    session = SessionSnapshot(
        SessionMeta(),
        SessionUiMeta(),
        SessionState("idle", None, 0, None, None, now()),
        SessionModeState(),
    )
    call = ToolCallRecord("batch", "call", 0, alias.definition.name, {"command": "Get-Location"})
    registry = ToolRegistry()
    registry.register(alias)
    accepted = registry.get(call.tool_name).definition
    for tool, permission in ((installed, "approval"), (legacy, "deny")):
        registry.replace((call.tool_name,), (tool,))
        runtime = EngineTools(registry, lambda session, definition: definition.permission_mode)
        assert runtime.permission(session, call, accepted) == permission


@pytest.mark.parametrize(
    "shell",
    [
        None,
        CommandShell("bash", "/bin/bash", "Bash", "Bash"),
        CommandShell("sh", "/bin/sh", "Sh", "POSIX sh"),
        CommandShell("powershell", "C:/pwsh.exe", "PowerShell", "PowerShell 7"),
        CommandShell("windows_powershell", "C:/powershell.exe", "PowerShell", "Windows PowerShell"),
        CommandShell("cmd", "C:/cmd.exe", "CommandPrompt", "Windows Command Prompt"),
    ],
)
def test_builtin_tool_list_exposes_exactly_the_detected_shell(monkeypatch, shell) -> None:
    detect = Mock(return_value=shell)
    monkeypatch.setattr("ouro.tools.builtin.shell.detect_command_shell", detect)
    command_definitions = [
        tool.definition for tool in builtin_tools() if tool.definition.execution_variant is not None
    ]
    detect.assert_called_once_with()

    if shell is None:
        assert command_definitions == []
        return
    assert len(command_definitions) == 1
    assert command_definitions[0].name == shell.tool_name
    assert command_definitions[0].display_name == shell.display_name
    assert command_definitions[0].execution_variant == shell.kind


@pytest.mark.parametrize(
    ("shell", "required_guidance"),
    [
        (
            CommandShell("bash", "/bin/bash", "Bash", "Bash"),
            ("Bash syntax only", "pipefail", "command -v", "Unmatched globs"),
        ),
        (
            CommandShell("powershell", "C:/pwsh.exe", "PowerShell", "PowerShell 7"),
            (
                "PowerShell syntax only",
                "full cmdlet names",
                "Pipelines carry objects",
                "-LiteralPath",
                "$LASTEXITCODE",
                "Get-Command",
            ),
        ),
        (
            CommandShell("sh", "/bin/sh", "Sh", "POSIX sh"),
            ("portable sh syntax", "[[ ... ]]", "command -v", "Pipeline status"),
        ),
        (
            CommandShell(
                "cmd",
                "C:/Windows/cmd.exe",
                "CommandPrompt",
                "Windows Command Prompt",
            ),
            ("cmd syntax only", "metacharacters", "%NAME%", "where.exe"),
        ),
    ],
)
def test_shell_contract_exposes_dialect_specific_pitfalls(
    shell: CommandShell,
    required_guidance: tuple[str, ...],
) -> None:
    definition = builtin_command_tool(shell).definition

    assert definition.name == shell.tool_name
    assert definition.display_name == shell.display_name
    assert definition.execution_variant == shell.kind
    assert "non-interactive" in definition.description
    assert "variables and directory changes do not persist" in definition.description
    assert "Prefer Read/Write/Edit/Glob/Grep" in definition.description
    assert all(text in definition.description for text in required_guidance)
    properties = definition.parameters_schema["properties"]
    assert isinstance(properties, dict)
    assert all(
        isinstance(schema, dict) and "description" in schema for schema in properties.values()
    )


def test_powershell_command_is_bound_with_encoded_clean_session() -> None:
    shell = CommandShell(
        "windows_powershell",
        "C:/Windows/powershell.exe",
        "PowerShell",
        "Windows PowerShell",
    )

    prepared = shell.prepare_command("Write-Output 'hello' ")

    arguments = prepared.split()
    encoded = arguments[-1]
    import base64

    script = base64.b64decode(encoded).decode("utf-16-le")
    assert prepared.startswith("C:/Windows/powershell.exe -NoLogo -NoProfile -NonInteractive")
    assert "$ErrorActionPreference = 'Stop'" in script
    assert "$ProgressPreference = 'SilentlyContinue'" in script
    assert "[Console]::OutputEncoding" in script
    encoded_user_command = base64.b64encode(b"Write-Output 'hello' ").decode("ascii")
    assert encoded_user_command in script
    assert "[ScriptBlock]::Create" in script
    assert "[Console]::Error.WriteLine" in script
    assert "if (-not $?) { exit 1 }" in script


def test_bash_and_sh_commands_bind_the_selected_executable() -> None:
    bash = CommandShell("bash", "/opt/bin/bash", "Bash", "Bash")
    posix_shell = CommandShell("sh", "/opt/bin/sh", "Sh", "POSIX sh")

    bash_command = bash.prepare_command("printf '%s\\n' hello | grep hello")
    sh_command = posix_shell.prepare_command("printf '%s\\n' hello")

    assert bash_command.startswith("BASH_ENV= ENV= /opt/bin/bash")
    assert "--noprofile --norc -o pipefail -c" in bash_command
    assert sh_command.startswith("ENV= /opt/bin/sh -c")


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ("run_shell", "run_process"))
async def test_non_interactive_processes_do_not_inherit_terminal_input(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
) -> None:
    captured: dict[str, object] = {}
    process = SimpleNamespace(
        stdout=asyncio.StreamReader(),
        stderr=asyncio.StreamReader(),
        returncode=0,
        wait=AsyncMock(return_value=0),
    )
    process.stdout.feed_eof()
    process.stderr.feed_eof()

    async def fake_create(*_arguments: object, **kwargs: object) -> object:
        captured.update(kwargs)
        return SimpleNamespace(process=process, terminate=AsyncMock(), close=AsyncMock())

    monkeypatch.setattr("ouro.local.processes.commands.start_process", fake_create)
    if method == "run_shell":
        result = await ToolExecutionContext().run_shell("ignored", timeout_seconds=3)
    else:
        result = await ToolExecutionContext().run_process(("ignored",), timeout_seconds=3)

    assert result.returncode == 0
    assert captured["stdin"] is asyncio.subprocess.DEVNULL
    assert captured["stdout"] is asyncio.subprocess.PIPE
    assert captured["stderr"] is asyncio.subprocess.PIPE


@pytest.mark.asyncio
async def test_command_result_identifies_shell_and_preserves_both_output_streams() -> None:
    shell = CommandShell("bash", "/opt/bin/bash", "Bash", "Bash")
    seen_arguments: list[tuple[str, ...]] = []

    class RecordingContext(ToolExecutionContext):
        async def run_process(
            self,
            arguments: Sequence[str],
            *,
            cwd: str | Path | None = None,
            timeout_seconds: float = 30.0,
            environment: Mapping[str, str] | None = None,
            on_output: Callable[[Literal["stdout", "stderr"], bytes], Awaitable[None]]
            | None = None,
        ) -> ProcessResult:
            del cwd, timeout_seconds, environment
            seen_arguments.append(tuple(arguments))
            return ProcessResult(
                stdout="standard output",
                stderr="diagnostic output",
                returncode=7,
            )

    registry = ToolRegistry()
    registry.register(builtin_command_tool(shell))
    outcome = await invoke_native(
        registry,
        _invocation(shell, "run something"),
        context=RecordingContext(),
    )

    assert isinstance(outcome, ToolResult)
    assert isinstance(outcome.content, str)
    assert outcome.is_error is True
    assert outcome.content == ("stdout:\nstandard output\nstderr:\ndiagnostic output")
    assert outcome.structured["shell"] == "bash"
    assert outcome.structured["executable"] == "/opt/bin/bash"
    assert outcome.structured["returncode"] == 7
    assert seen_arguments == [shell.prepare_arguments("run something")]


@pytest.mark.asyncio
async def test_detected_shell_executes_its_own_syntax(tmp_path) -> None:
    shell = detect_command_shell()
    if shell is None:
        pytest.skip("no supported command shell is installed")
    command = {
        "bash": "printf '%s\\n' shell-ok",
        "sh": "printf '%s\\n' shell-ok",
        "powershell": "Write-Output 'shell-ok'",
        "windows_powershell": "Write-Output 'shell-ok'",
        "cmd": "echo shell-ok",
    }[shell.kind]
    registry = ToolRegistry()
    registry.register(builtin_command_tool(shell))

    outcome = await invoke_native(
        registry,
        _invocation(shell, command),
        context=ToolExecutionContext(workspace=tmp_path),
    )

    assert isinstance(outcome, ToolResult)
    assert isinstance(outcome.content, str)
    assert outcome.is_error is False
    assert outcome.content.strip() == "shell-ok"
    assert outcome.structured["shell"] == shell.kind
    assert Path(outcome.structured["executable"]) == Path(shell.executable)
    assert outcome.structured["timed_out"] is False


@pytest.mark.asyncio
async def test_detected_shell_surfaces_command_failure(tmp_path) -> None:
    shell = detect_command_shell()
    if shell is None:
        pytest.skip("no supported command shell is installed")
    command = {
        "bash": "printf '%s\\n' shell-failed >&2; exit 7",
        "sh": "printf '%s\\n' shell-failed >&2; exit 7",
        "powershell": "Write-Error 'shell-failed'",
        "windows_powershell": "Write-Error 'shell-failed'",
        "cmd": "echo shell-failed 1>&2 & exit /b 7",
    }[shell.kind]
    registry = ToolRegistry()
    registry.register(builtin_command_tool(shell))

    outcome = await invoke_native(
        registry,
        _invocation(shell, command),
        context=ToolExecutionContext(workspace=tmp_path),
    )

    assert isinstance(outcome, ToolResult)
    assert isinstance(outcome.content, str)
    assert outcome.is_error is True
    assert outcome.exit_code not in (0, None)
    assert "shell-failed" in outcome.content
    assert "CLIXML" not in outcome.content


@pytest.mark.asyncio
async def test_process_boundary_drains_large_streams_with_one_shared_memory_cap() -> None:
    limit = 4096
    context = ToolExecutionContext(max_output_chars=limit)
    command = _python_command(
        "import sys; "
        "sys.stdout.buffer.write(bytes([111]) * 200000); sys.stdout.flush(); "
        "sys.stderr.buffer.write(bytes([101]) * 200000); sys.stderr.flush()"
    )

    result = await context.run_shell(command, timeout_seconds=10)

    assert result.returncode == 0
    assert result.stdout_truncated is True
    assert result.stderr_truncated is True
    assert len(result.stdout) + len(result.stderr) <= limit + 128
    assert "output truncated" in result.stdout
    assert "output truncated" in result.stderr


@pytest.mark.asyncio
async def test_builtin_shell_reports_pipe_and_final_result_truncation() -> None:
    shell = detect_command_shell()
    if shell is None:
        pytest.skip("no supported command shell is installed")
    limit = 4096
    registry = ToolRegistry()
    registry.register(builtin_command_tool(shell))
    command = _python_command_for_shell(
        shell,
        "import sys; "
        "sys.stdout.buffer.write(bytes([111]) * 200000); sys.stdout.flush(); "
        "sys.stderr.buffer.write(bytes([101]) * 200000); sys.stderr.flush()",
    )

    outcome = await invoke_native(
        registry,
        _invocation(shell, command),
        context=ToolExecutionContext(max_output_chars=limit),
    )

    assert isinstance(outcome, ToolResult)
    assert isinstance(outcome.content, str)
    assert outcome.structured["stdout_truncated"] is True
    assert outcome.structured["stderr_truncated"] is True
    assert outcome.metadata["output_truncated"] is True
    assert len(outcome.content) == limit


@pytest.mark.asyncio
async def test_process_boundary_replaces_invalid_utf8_without_losing_status() -> None:
    context = ToolExecutionContext(max_output_chars=1024)

    result = await context.run_shell(
        _python_command("import sys; sys.stdout.buffer.write(b'\\xffok')"),
        timeout_seconds=10,
    )

    assert result.returncode == 0
    assert result.stdout == "�ok"
    assert result.stdout_truncated is False


@pytest.mark.asyncio
async def test_process_boundary_timeout_releases_inherited_pipes_within_deadline() -> None:
    context = ToolExecutionContext(max_output_chars=1024, poll_interval=0.01)
    child_script = "import time; time.sleep(30)"
    command = _python_command(
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {child_script!r}], "
        "stdout=sys.stdout, stderr=sys.stderr); time.sleep(30)"
    )

    result = await context.run_shell(command, timeout_seconds=0.1)

    assert result.timed_out is True


@pytest.mark.asyncio
async def test_process_boundary_abort_releases_process_tree() -> None:
    signal = AbortSignal()
    context = ToolExecutionContext(
        signal=signal,
        max_output_chars=1024,
        poll_interval=0.01,
    )
    running = create_task(
        context.run_shell(
            _python_command("import time; print('started', flush=True); time.sleep(30)"),
            timeout_seconds=30,
        )
    )
    await sleep(0.1)
    signal.abort("test abort")

    with pytest.raises(ToolExecutionAborted, match="test abort"):
        await running
