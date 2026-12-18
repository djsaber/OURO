from __future__ import annotations

import shutil
from unittest.mock import AsyncMock, Mock

import pytest

from ouro.tools import (
    ProcessResult,
    ToolExecutionAborted,
    ToolExecutionContext,
    ToolInvocation,
    builtin_tools,
)
from ouro.tools.builtin.search import registration, ripgrep
from ouro.tools.builtin.search.registration import builtin_grep_tool, detect_ripgrep
from ouro.tools.schema import tool_argument_error


def _call(**arguments):
    return ToolInvocation(session_id="s", run_id="r", tool_name="Grep", arguments=arguments)


@pytest.mark.parametrize(
    "commands, expected",
    [
        ({"rg": "/bin/rg", "grep": "/bin/grep"}, "/bin/rg"),
        ({"grep": "/bin/grep"}, None),
        ({"rg": "C:/bin/rg.exe"}, "C:/bin/rg.exe"),
        ({}, None),
    ],
)
def test_detection_only_selects_ripgrep(commands, expected):
    assert detect_ripgrep(resolve_executable=commands.get) == expected


@pytest.mark.parametrize("executable", ["/native/rg", None])
@pytest.mark.parametrize("external", [False, True])
async def test_registry_binds_both_search_tools_with_one_detection(
    monkeypatch, tmp_path, executable, external
):
    detect = Mock(return_value=executable)
    monkeypatch.setattr(registration, "detect_ripgrep", detect)
    tools = {tool.definition.name: tool for tool in builtin_tools()}
    tool = tools["Grep"]
    assert tool.definition.effect == "read_only"
    assert tool.definition.permission_mode == "auto"
    assert {"multiline", "type", "exclude_dirs", "fixed_strings", "head_limit", "offset"} <= (
        tool.definition.parameters_schema["properties"].keys()
    )
    assert not (
        {"-A", "-B", "-n", "timeout_seconds"}
        & tool.definition.parameters_schema["properties"].keys()
    )
    (tmp_path / "one.txt").write_text("needle", encoding="utf-8")
    workspace = tmp_path / "workspace" if external else tmp_path
    workspace.mkdir(exist_ok=True)
    context = ToolExecutionContext(workspace=workspace)
    context.run_process = AsyncMock(return_value=ProcessResult("", "", 1))
    for name, pattern in (("Glob", "*.txt"), ("Grep", "needle")):
        result = await tools[name].execute(
            ToolInvocation(
                session_id="s",
                run_id="r",
                tool_name=name,
                arguments={"pattern": pattern, "path": ".." if external else "."},
            ),
            context=context,
        )
        assert not result.is_error
        if executable is None:
            assert result.content == "one.txt"
    if executable is None:
        context.run_process.assert_not_called()
    else:
        assert context.run_process.await_count == 2
        assert all(call.args[0][0] == executable for call in context.run_process.call_args_list)
    detect.assert_called_once_with()


def test_definition_is_identical_across_backends():
    assert builtin_grep_tool(None).definition == builtin_grep_tool("/bin/rg").definition
    assert builtin_grep_tool("/bin/rg").definition == builtin_grep_tool("C:/bin/rg.exe").definition


@pytest.mark.parametrize("options", [{"-C": -1}, {"-i": 1}, {"-A": 1}, {"timeout_seconds": 5}])
async def test_invalid_arguments_never_start_processes(tmp_path, options):
    tool = builtin_grep_tool("/native/rg")
    invocation = _call(pattern="x", **options)
    context = ToolExecutionContext(workspace=tmp_path)
    context.run_process = AsyncMock()
    [field] = options
    error = tool_argument_error(tool.definition, invocation.arguments)
    assert error and field in error.partition(";")[0]
    with pytest.raises(ValueError, match=field):
        await tool.execute(invocation, context=context)
    context.run_process.assert_not_called()


async def test_process_arguments_are_literal_and_configuration_is_disabled(tmp_path):
    target = tmp_path / "- with spaces.txt"
    target.write_text("needle", encoding="utf-8")
    context = ToolExecutionContext(workspace=tmp_path)
    context.run_process = AsyncMock(return_value=ProcessResult("", "", 1))
    pattern = "--pre=program; $(command) | &"
    result = await builtin_grep_tool("/native/rg").execute(
        _call(pattern=pattern, path=target.name, fixed_strings=True, **{"-i": True}),
        context=context,
    )
    assert not result.is_error
    call = context.run_process.call_args
    argv = call.args[0]
    assert argv[0] == "/native/rg"
    assert "--json" in argv and "--no-config" in argv and "-i" in argv
    assert argv[-4:] == ["-e", pattern, "--", f"./{target.name}"]
    assert call.kwargs["cwd"] == tmp_path


@pytest.mark.parametrize(
    "process, error, expected",
    [
        (ProcessResult("", "", 1), False, "No matches found."),
        (ProcessResult("", "invalid regex", 2), True, "invalid regex"),
        (ProcessResult("", "", -1, timed_out=True), True, "Search timed out."),
    ],
)
async def test_native_exit_and_timeout_semantics(tmp_path, process, error, expected):
    context = ToolExecutionContext(workspace=tmp_path)
    context.run_process = AsyncMock(return_value=process)
    result = await builtin_grep_tool("/native/rg").execute(_call(pattern="x"), context=context)
    assert result.is_error is error
    assert expected in result.content
    context.run_process.assert_awaited_once()


async def test_paths_and_sensitive_files_are_checked_before_execution(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".env.local").write_text("secret", encoding="utf-8")
    context = ToolExecutionContext(workspace=workspace)
    context.run_process = AsyncMock()
    tool = builtin_grep_tool("/native/rg")
    result = await tool.execute(_call(pattern="x", path=".env.local"), context=context)
    assert result.is_error and "sensitive" in result.content
    context.run_process.assert_not_called()


async def test_aborted_search_does_not_spawn_a_process(tmp_path):
    context = ToolExecutionContext(workspace=tmp_path)
    context.cancel("cancel search")
    context.run_process = AsyncMock()
    with pytest.raises(ToolExecutionAborted, match="cancel search"):
        await builtin_grep_tool(registration.detect_ripgrep()).execute(
            _call(pattern="x"), context=context
        )
    context.run_process.assert_not_called()


@pytest.fixture
def native_tool():
    executable = shutil.which("rg")
    if executable is None:
        pytest.skip("ripgrep is not installed")
    return builtin_grep_tool(executable)


def _write(root, path, content="needle\n"):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


async def test_python_and_ripgrep_backends_match_on_core_semantics(tmp_path, native_tool):
    _write(tmp_path, "visible.txt", "needle\n")
    _write(tmp_path, ".hidden.txt", "needle\n")
    _write(tmp_path, "ignored.txt", "needle\n")
    _write(tmp_path, "nested/.env.local", "needle\n")
    _write(tmp_path, ".env", "needle\n")
    _write(tmp_path, ".git/data", "needle\n")
    _write(tmp_path, ".gitignore", "ignored.txt\n")
    _write(tmp_path, "src/main.py", "hello\nworld\nNEEDLE.*\nafter\n")
    _write(tmp_path, "src/notes.txt", "hello\nworld\n")

    py_tool = builtin_grep_tool(None)
    context = ToolExecutionContext(workspace=tmp_path)

    queries = [
        {"pattern": "needle", "glob": "*.txt"},
        {"pattern": "needle", "glob": "*.txt", "include_ignored": True},
        {"pattern": "hello", "glob": "*.txt", "type": "py"},
        {"pattern": "hello", "glob": "src/**", "type": "py"},
        {"pattern": "hello.*world", "multiline": True, "output_mode": "count_matches"},
        {
            "pattern": "needle.*",
            "fixed_strings": True,
            "output_mode": "content",
            "-C": 1,
            "-i": True,
        },
        {"pattern": "hello", "output_mode": "content", "head_limit": 1, "offset": 1},
    ]
    for query in queries:
        py_result = await py_tool.execute(_call(**query), context=context)
        rg_result = await native_tool.execute(_call(**query), context=context)
        assert py_result.is_error == rg_result.is_error is False
        assert py_result.structured == rg_result.structured
        assert py_result.content == rg_result.content

    # Specifically verify the 3 former divergences stay aligned:
    ignored_glob = await native_tool.execute(_call(pattern="needle", glob="*.txt"), context=context)
    assert "ignored.txt" not in ignored_glob.structured["files"]
    intersect = await native_tool.execute(
        _call(pattern="hello", glob="*.txt", type="py"), context=context
    )
    assert intersect.structured["total"] == 0
    multiline_count = await native_tool.execute(
        _call(pattern="hello.*world", multiline=True, output_mode="count_matches"),
        context=context,
    )
    assert multiline_count.structured["total"] == 4


async def test_real_explicit_file_and_large_file_skip(tmp_path, native_tool, monkeypatch):
    _write(tmp_path, "-")
    result = await native_tool.execute(
        _call(pattern="needle", path="-", glob="*.py"),
        context=ToolExecutionContext(workspace=tmp_path),
    )
    assert not result.is_error
    assert result.structured["files"] == ["-"]

    monkeypatch.setattr(ripgrep, "_MAX_SEARCHABLE_FILE_BYTES", 32)
    _write(tmp_path, "large.txt", "needle\n" * 10)
    _write(tmp_path, "small.txt")
    context = ToolExecutionContext(workspace=tmp_path)
    result = await native_tool.execute(_call(pattern="needle"), context=context)
    assert not result.is_error
    assert "small.txt" in result.structured["files"]
    assert "large.txt" not in result.structured["files"]
    result = await native_tool.execute(_call(pattern="needle", path="large.txt"), context=context)
    assert not result.is_error and result.content == "No matches found."


async def test_real_search_skips_directory_symlinks(tmp_path, native_tool, make_symlink):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    _write(root, "visible.txt")
    _write(outside, "external.txt")
    make_symlink(root / "link", outside, directory=True)
    result = await native_tool.execute(
        _call(pattern="needle"), context=ToolExecutionContext(workspace=root)
    )
    assert not result.is_error
    assert result.structured["files"] == ["visible.txt"]


async def test_real_ripgrep_ignores_external_config_and_reports_invalid_regex(
    tmp_path, native_tool, monkeypatch
):
    _write(tmp_path, "src/main.py", "hello\nworld\n")
    config = _write(tmp_path, "config", "--glob=!*.py\n")
    monkeypatch.setenv("RIPGREP_CONFIG_PATH", str(config))
    context = ToolExecutionContext(workspace=tmp_path)
    result = await native_tool.execute(
        _call(pattern="hello.*world", multiline=True, type="py", output_mode="content"),
        context=context,
    )
    assert not result.is_error
    assert result.content == "src/main.py:1:hello\nsrc/main.py:2:world"
    bad = await native_tool.execute(_call(pattern="["), context=context)
    assert bad.is_error


@pytest.mark.parametrize("offset", [0, 1, 2])
async def test_content_page_keeps_context_across_adjacent_hits_and_directories(
    tmp_path, native_tool, offset
):
    _write(tmp_path, "nested/a.txt", "hit 1\nhit 2\nafter\n")
    _write(tmp_path, "z.txt", "hit 3\n")
    query = _call(pattern="hit", output_mode="content", head_limit=1, offset=offset, **{"-C": 1})
    context = ToolExecutionContext(workspace=tmp_path)
    expected = await builtin_grep_tool(None).execute(query, context=context)
    actual = await native_tool.execute(query, context=context)
    assert actual.structured == expected.structured
    assert actual.content == expected.content
    assert f"hit {offset + 1}" in actual.content
    if offset < 2:
        assert "hit 1" in actual.content and "hit 2" in actual.content
