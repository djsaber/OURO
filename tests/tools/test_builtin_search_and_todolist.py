from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from ouro.tools import Tool, ToolExecutionContext, ToolInvocation, ToolResult, builtin_tools
from ouro.tools.builtin.search import grep, registration


def _tools() -> dict[str, Tool]:
    return {tool.definition.name: tool for tool in builtin_tools()}


def _call(name: str, arguments: dict[str, object], *, session_id: str = "s1") -> ToolInvocation:
    return ToolInvocation(
        tool_call_id="call-1",
        session_id=session_id,
        run_id="run-1",
        tool_name=name,
        arguments=arguments,
    )


def _write(root: Path, relative: str, content: str | bytes, *, mtime: float | None = None) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    return root


@pytest.fixture
def context(workspace: Path) -> ToolExecutionContext:
    return ToolExecutionContext(workspace=workspace)


@pytest.fixture(autouse=True)
def python_search_backend(monkeypatch):
    monkeypatch.setattr(registration, "detect_ripgrep", lambda: None)


@pytest.fixture(params=["python", "ripgrep"])
def glob_backend(request, monkeypatch, python_search_backend):
    executable = shutil.which("rg") if request.param == "ripgrep" else None
    if request.param == "ripgrep" and executable is None:
        pytest.skip("ripgrep is not installed")
    monkeypatch.setattr(registration, "detect_ripgrep", lambda: executable)


def test_grep_small_file_does_not_allocate_the_full_file_limit(workspace):
    import tracemalloc

    target = _write(workspace, "small.txt", b"needle\n" * 100)
    tracemalloc.start()
    try:
        assert grep._read_searchable_text(target) == "needle\n" * 100
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 1024 * 1024


@pytest.mark.parametrize("extra", [0, 1])
def test_grep_retains_exact_file_size_limit(workspace, monkeypatch, extra):
    limit = 100_000
    monkeypatch.setattr(grep, "_MAX_SEARCHABLE_FILE_BYTES", limit)
    content = "a" * (limit + extra)
    target = _write(workspace, "bounded.txt", content)
    assert grep._read_searchable_text(target) == (None if extra else content)


def test_search_and_todolist_tools_are_assembled_as_host_builtins() -> None:
    tools = _tools()

    assert {"Glob", "Grep", "TodoList"} <= tools.keys()
    assert all(tools[name].definition.source == "builtin" for name in ("Glob", "Grep", "TodoList"))
    assert all(
        "plugin_id" not in tools[name].definition.metadata for name in ("Glob", "Grep", "TodoList")
    )


@pytest.mark.parametrize("mode", ["files_with_matches", "count_matches"])
@pytest.mark.parametrize("single_file", [False, True])
def test_grep_summary_does_not_materialize_content(
    context, workspace, monkeypatch, mode, single_file
):
    target = _write(workspace, "matches.txt", "needle\n" * 25_000)

    def unexpected_content(*args, **kwargs):
        pytest.fail("summary queries must not construct matched content or context")

    monkeypatch.setattr(grep, "MatchedLine", unexpected_content)
    result = _tools()["Grep"].handler(
        _call(
            "Grep",
            {
                "pattern": "needle",
                "output_mode": mode,
                "path": str(target if single_file else workspace),
                "-C": 100,
            },
        ),
        context,
    )
    assert isinstance(result, ToolResult) and isinstance(result.content, str)
    if mode == "count_matches":
        assert result.structured["total"] == 25_000
        assert result.structured["files"] == [{"path": "matches.txt", "count": 25_000}]
    else:
        assert result.structured["files"] == ["matches.txt"]


@pytest.mark.parametrize("single_file", [False, True])
def test_grep_multiline_empty_file_has_no_matched_lines(context, workspace, single_file):
    target = _write(workspace, "empty.txt", "")
    result = _tools()["Grep"].handler(
        _call(
            "Grep",
            {
                "pattern": "^",
                "multiline": True,
                "output_mode": "content",
                "path": str(target if single_file else workspace),
            },
        ),
        context,
    )
    assert isinstance(result, ToolResult) and isinstance(result.content, str)
    assert result.structured["total"] == 0


@pytest.mark.usefixtures("glob_backend")
async def test_glob_bare_pattern_matches_recursively_sorted_by_mtime(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    old = _write(workspace, "src/old.py", "old", mtime=1_000)
    new = _write(workspace, "new.py", "new", mtime=2_000)
    _write(workspace, "src/readme.md", "doc", mtime=3_000)
    tools = _tools()

    output = await tools["Glob"].execute(_call("Glob", {"pattern": "*.py"}), context=context)
    assert isinstance(output, ToolResult) and isinstance(output.content, str)

    expected = "\n".join(path.relative_to(workspace).as_posix() for path in (new, old))
    assert output.content == expected
    assert output.structured["total"] == 2


@pytest.mark.usefixtures("glob_backend")
async def test_glob_anchored_pattern_matches_one_level(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    _write(workspace, "src/top.py", "a")
    _write(workspace, "src/pkg/nested.py", "b")
    tools = _tools()

    output = await tools["Glob"].execute(_call("Glob", {"pattern": "src/*.py"}), context=context)
    assert isinstance(output, ToolResult) and isinstance(output.content, str)

    assert output.content == "src/top.py"


@pytest.mark.usefixtures("glob_backend")
async def test_glob_brace_expansion(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    _write(workspace, "a/main.ts", "a")
    _write(workspace, "b/main.tsx", "b")
    _write(workspace, "c/main.js", "c")
    tools = _tools()

    output = await tools["Glob"].execute(_call("Glob", {"pattern": "*.{ts,tsx}"}), context=context)
    assert isinstance(output, ToolResult) and isinstance(output.content, str)

    assert set(output.content.splitlines()) == {"a/main.ts", "b/main.tsx"}


@pytest.mark.usefixtures("glob_backend")
async def test_glob_respects_gitignore_and_include_ignored(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    _write(workspace, ".gitignore", "build/\n")
    _write(workspace, "src/app.py", "a")
    _write(workspace, "build/out.py", "b")
    tools = _tools()

    default = await tools["Glob"].execute(_call("Glob", {"pattern": "*.py"}), context=context)
    assert isinstance(default, ToolResult) and isinstance(default.content, str)
    included = await tools["Glob"].execute(
        _call("Glob", {"pattern": "*.py", "include_ignored": True}),
        context=context,
    )
    assert isinstance(included, ToolResult) and isinstance(included.content, str)

    assert default.content == "src/app.py"
    assert set(included.content.splitlines()) == {"src/app.py", "build/out.py"}


@pytest.mark.usefixtures("glob_backend")
async def test_glob_respects_nested_gitignore(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    _write(workspace, "src/.gitignore", "generated/\n")
    _write(workspace, "src/kept.py", "a")
    _write(workspace, "src/generated/skip.py", "b")
    tools = _tools()

    output = await tools["Glob"].execute(_call("Glob", {"pattern": "*.py"}), context=context)
    assert isinstance(output, ToolResult) and isinstance(output.content, str)

    assert output.content == "src/kept.py"


@pytest.mark.usefixtures("glob_backend")
@pytest.mark.parametrize("parent_ignore", [".gitignore", ".ignore", ".rgignore"])
async def test_glob_ignore_file_kind_precedes_directory_depth(workspace, context, parent_ignore):
    _write(workspace, parent_ignore, "*.py\n")
    _write(workspace, "src/.gitignore", "!kept.py\n")
    _write(workspace, "src/kept.py", "")
    _write(workspace, "src/skipped.py", "")
    result = await _tools()["Glob"].execute(_call("Glob", {"pattern": "*.py"}), context=context)
    assert isinstance(result, ToolResult) and isinstance(result.content, str)
    assert result.structured["matches"] == (
        ["src/kept.py"] if parent_ignore == ".gitignore" else []
    )


@pytest.mark.usefixtures("glob_backend")
async def test_glob_always_excludes_sensitive_files_and_vcs_metadata(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    _write(workspace, ".env", "SECRET=1")
    _write(workspace, ".env.local", "SECRET=2")
    _write(workspace, ".git/config", "vcs")
    _write(workspace, "visible.txt", "ok")
    tools = _tools()

    output = await tools["Glob"].execute(
        _call("Glob", {"pattern": "**/*", "include_ignored": True}),
        context=context,
    )
    assert isinstance(output, ToolResult) and isinstance(output.content, str)

    assert output.content == "visible.txt"


@pytest.mark.usefixtures("glob_backend")
async def test_glob_truncates_at_hundred_matches(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    for index in range(105):
        _write(workspace, f"files/file_{index:03}.txt", "x")
    tools = _tools()

    output = await tools["Glob"].execute(_call("Glob", {"pattern": "files/*.txt"}), context=context)
    assert isinstance(output, ToolResult) and isinstance(output.content, str)

    lines = output.content.splitlines()
    assert lines[0] == "[Truncated at 100 matches — use a more specific pattern]"
    assert lines[1] == "Only the first 100 matches are returned."
    assert len(lines) == 102
    assert output.structured["total"] == 105
    assert output.structured["truncated"] is True


@pytest.mark.usefixtures("glob_backend")
async def test_glob_reports_empty_result_and_rejects_file_root(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    target = _write(workspace, "plain.txt", "x")
    tools = _tools()

    empty = await tools["Glob"].execute(_call("Glob", {"pattern": "*.rs"}), context=context)
    assert isinstance(empty, ToolResult) and isinstance(empty.content, str)
    assert empty.content == "No files found."

    with pytest.raises(ValueError, match="not a directory"):
        await tools["Glob"].execute(
            _call("Glob", {"pattern": "*.txt", "path": str(target)}),
            context=context,
        )


async def test_grep_content_mode_formats_path_line_and_text(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    _write(workspace, "src/main.py", "def main():\n    return 1\n")
    tools = _tools()

    output = tools["Grep"].handler(
        _call("Grep", {"pattern": "return", "output_mode": "content"}),
        context,
    )
    assert isinstance(output, ToolResult) and isinstance(output.content, str)

    assert output.content == "src/main.py:2:    return 1"
    assert output.structured["total"] == 1


async def test_grep_case_insensitive_always_shows_line_numbers(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    _write(workspace, "notes.txt", "Hello World\n")
    tools = _tools()

    output = tools["Grep"].handler(
        _call(
            "Grep",
            {"pattern": "hello", "output_mode": "content", "-i": True},
        ),
        context,
    )
    assert isinstance(output, ToolResult) and isinstance(output.content, str)

    assert output.content == "notes.txt:1:Hello World"


async def test_grep_context_lines_merge_and_separate_blocks(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    _write(
        workspace,
        "log.txt",
        "one\ntwo\nthree\nfour\nfive\nsix\nseven\neight\nnine\nten\n",
    )
    tools = _tools()

    output = tools["Grep"].handler(
        _call("Grep", {"pattern": "two|nine", "output_mode": "content", "-C": 1}),
        context,
    )
    assert isinstance(output, ToolResult) and isinstance(output.content, str)

    assert output.content == (
        "log.txt-1-one\n"
        "log.txt:2:two\n"
        "log.txt-3-three\n"
        "--\n"
        "log.txt-8-eight\n"
        "log.txt:9:nine\n"
        "log.txt-10-ten"
    )


async def test_grep_glob_filter_matches_basename_and_anchored_path(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    _write(workspace, "src/main.py", "needle\n")
    _write(workspace, "docs/guide.md", "needle\n")
    tools = _tools()

    basename = tools["Grep"].handler(
        _call("Grep", {"pattern": "needle", "glob": "*.py"}),
        context,
    )
    assert isinstance(basename, ToolResult) and isinstance(basename.content, str)
    anchored = tools["Grep"].handler(
        _call("Grep", {"pattern": "needle", "glob": "**/docs/**"}),
        context,
    )
    assert isinstance(anchored, ToolResult) and isinstance(anchored.content, str)

    assert basename.content == "src/main.py"
    assert anchored.content == "docs/guide.md"


async def test_grep_type_filter_and_unknown_type(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    _write(workspace, "src/main.py", "needle\n")
    _write(workspace, "src/main.ts", "needle\n")
    tools = _tools()

    output = tools["Grep"].handler(
        _call("Grep", {"pattern": "needle", "type": "py"}),
        context,
    )
    assert isinstance(output, ToolResult) and isinstance(output.content, str)
    assert output.content == "src/main.py"

    with pytest.raises(ValueError, match="unsupported file type"):
        tools["Grep"].handler(_call("Grep", {"pattern": "needle", "type": "cobol"}), context)


async def test_grep_files_with_matches_sorted_by_mtime(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    _write(workspace, "old.py", "needle\n", mtime=1_000)
    _write(workspace, "new.py", "needle\n", mtime=2_000)
    tools = _tools()

    output = tools["Grep"].handler(_call("Grep", {"pattern": "needle"}), context)
    assert isinstance(output, ToolResult) and isinstance(output.content, str)

    assert output.content == "new.py\nold.py"


async def test_grep_count_matches_reports_aggregate_and_per_file_counts(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    _write(workspace, "a.py", "needle\nneedle\n")
    _write(workspace, "b.py", "needle\n")
    tools = _tools()

    output = tools["Grep"].handler(
        _call("Grep", {"pattern": "needle", "output_mode": "count_matches"}),
        context,
    )
    assert isinstance(output, ToolResult) and isinstance(output.content, str)

    assert output.content == "Found 3 matches in 2 files.\na.py:2\nb.py:1"


async def test_grep_head_limit_and_offset_paginate_content(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    _write(workspace, "big.txt", "".join(f"hit {index}\n" for index in range(10)))
    tools = _tools()

    first = tools["Grep"].handler(
        _call("Grep", {"pattern": "hit", "output_mode": "content", "head_limit": 3}),
        context,
    )
    assert isinstance(first, ToolResult) and isinstance(first.content, str)
    second = tools["Grep"].handler(
        _call(
            "Grep",
            {"pattern": "hit", "output_mode": "content", "head_limit": 3, "offset": 3},
        ),
        context,
    )
    assert isinstance(second, ToolResult) and isinstance(second.content, str)

    assert first.content == (
        "big.txt:1:hit 0\n"
        "big.txt:2:hit 1\n"
        "big.txt:3:hit 2\n"
        "Results truncated to 3 lines (total: 10). Use offset=3 to see more."
    )
    assert second.content.startswith("big.txt:4:hit 3\nbig.txt:5:hit 4\nbig.txt:6:hit 5\n")
    assert "Use offset=6 to see more." in second.content


async def test_grep_invalid_regex_is_a_clear_error(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    _write(workspace, "a.txt", "x\n")
    tools = _tools()

    output = tools["Grep"].handler(_call("Grep", {"pattern": "([unclosed"}), context)
    assert isinstance(output, ToolResult)
    assert output.is_error and "invalid regular expression" in str(output.content)


async def test_grep_skips_binary_and_sensitive_files(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    _write(workspace, "binary.bin", b"needle\x00needle\n")
    _write(workspace, ".env", "needle\n")
    _write(workspace, "text.txt", "needle\n")
    tools = _tools()

    output = tools["Grep"].handler(
        _call("Grep", {"pattern": "needle", "include_ignored": True}),
        context,
    )
    assert isinstance(output, ToolResult) and isinstance(output.content, str)

    assert output.content == "text.txt"


async def test_grep_multiline_pattern_spans_lines(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    _write(workspace, "code.py", "def f():\n    pass\n")
    tools = _tools()

    output = tools["Grep"].handler(
        _call(
            "Grep",
            {"pattern": "def f\\(\\):\\n    pass", "output_mode": "content", "multiline": True},
        ),
        context,
    )
    assert isinstance(output, ToolResult) and isinstance(output.content, str)

    assert output.content == "code.py:1:def f():\ncode.py:2:    pass"


async def test_grep_searches_hidden_files_by_default(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    _write(workspace, ".github/workflows/ci.yml", "needle\n")
    tools = _tools()

    output = tools["Grep"].handler(_call("Grep", {"pattern": "needle"}), context)
    assert isinstance(output, ToolResult) and isinstance(output.content, str)

    assert output.content == ".github/workflows/ci.yml"


async def test_grep_explicit_file_path_and_sensitive_refusal(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    target = _write(workspace, "one.txt", "needle\n")
    env = _write(workspace, ".env", "needle\n")
    tools = _tools()

    output = tools["Grep"].handler(
        _call("Grep", {"pattern": "needle", "path": str(target), "output_mode": "content"}),
        context,
    )
    assert isinstance(output, ToolResult) and isinstance(output.content, str)
    assert output.content == "one.txt:1:needle"

    refused = tools["Grep"].handler(
        _call("Grep", {"pattern": "needle", "path": str(env)}),
        context,
    )
    assert isinstance(refused, ToolResult) and isinstance(refused.content, str)
    assert refused.is_error is True
    assert "sensitive" in refused.content


async def test_grep_reports_no_matches(
    workspace: Path,
    context: ToolExecutionContext,
) -> None:
    _write(workspace, "a.txt", "x\n")
    tools = _tools()

    output = tools["Grep"].handler(_call("Grep", {"pattern": "absent"}), context)
    assert isinstance(output, ToolResult) and isinstance(output.content, str)

    assert output.content == "No matches found."


async def _todo(tool, arguments, *, session_id="s1"):
    return await tool.execute(
        _call("TodoList", arguments, session_id=session_id),
        context=ToolExecutionContext(),
    )


async def test_todolist_renders_supplied_items_without_harness() -> None:
    tools = _tools()
    tool = tools["TodoList"]
    schema: dict[str, Any] = tool.definition.parameters_schema
    item_schema = schema["$defs"]["TodoItem"]
    assert "title" in item_schema["required"]
    assert "title" not in item_schema["properties"]["title"]
    todos = [
        {"title": "任务 A - 新建待处理", "status": "pending"},
        {"title": "任务 B - 进行中", "status": "in_progress"},
        {"title": "任务 C - 已完成", "status": "done"},
    ]
    result = await _todo(tool, {"todos": todos})
    assert result.content.startswith(
        "Current todo list:\n"
        "  [pending] 任务 A - 新建待处理\n"
        "  [in_progress] 任务 B - 进行中\n"
        "  [done] 任务 C - 已完成"
    )
    assert result.structured == {"todos": todos}
    assert set(result.model_fields_set) <= {
        "tool_name",
        "tool_call_id",
        "structured",
        "content",
        "is_error",
        "ended_at",
    }
    empty = await _todo(tool, {"todos": []})
    assert empty.content == "Todo list is empty."
    assert empty.structured == {"todos": []}
    assert empty.model_fields_set == result.model_fields_set


@pytest.mark.parametrize("session_id", ["s1", "s2"])
async def test_todolist_calls_are_independent(session_id) -> None:
    tool = _tools()["TodoList"]
    first_arguments = {"todos": [{"title": "first", "status": "pending"}]}
    second_arguments = {"todos": [{"title": "second", "status": "done"}]}

    first = await _todo(tool, first_arguments)
    second = await _todo(tool, second_arguments, session_id=session_id)
    repeated = await _todo(tool, first_arguments)

    assert first.structured == repeated.structured == first_arguments
    assert second.structured == second_arguments
    assert first.content == repeated.content
    assert "first" not in second.content
    assert first.model_fields_set == second.model_fields_set == repeated.model_fields_set


async def test_todolist_rejects_invalid_items() -> None:
    tools = _tools()
    with pytest.raises(ValueError, match="status"):
        await _todo(tools["TodoList"], {"todos": [{"title": "x", "status": "doing"}]})
    with pytest.raises(ValueError, match="title"):
        await _todo(tools["TodoList"], {"todos": [{"title": "", "status": "done"}]})
    with pytest.raises(ValueError, match="todos"):
        await _todo(tools["TodoList"], {"todos": "not-a-list"})
