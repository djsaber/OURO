from __future__ import annotations

import os
import re
import shutil
from unittest.mock import AsyncMock

import pytest

from ouro.tools import ToolExecutionContext, ToolInvocation
from ouro.tools.builtin.search import registration


@pytest.fixture(params=["python", "ripgrep"])
def grep_tool(request, monkeypatch):
    if request.param == "python":
        monkeypatch.setattr(registration, "detect_ripgrep", lambda: None)
    elif shutil.which("rg") is None:
        pytest.skip("ripgrep is not installed")
    return registration.builtin_grep_tool(registration.detect_ripgrep())


def _call(**arguments):
    return ToolInvocation(session_id="s", run_id="r", tool_name="Grep", arguments=arguments)


def _write(root, relative, content="needle\n"):
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8", newline="")
    return target


@pytest.mark.parametrize("include_ignored", [False, True])
async def test_directory_exclusions_override_includes_and_preserve_root_scope(
    tmp_path,
    grep_tool,
    include_ignored,
):
    excluded = (
        "node_modules/a.py",
        "src/node_modules/b.py",
        "vendor/generated/c.py",
        "cache[1]/d.py",
    )
    kept = ("src/main.py", "other/vendor/generated/e.py", "cache1/f.py", "upper/Node_Modules/g.py")
    for relative in (*excluded, *kept):
        _write(tmp_path, relative)
    _write(tmp_path, ".gitignore", "!node_modules/\n!vendor/\n")
    result = await grep_tool.execute(
        _call(
            pattern="needle",
            glob="*.py",
            include_ignored=include_ignored,
            exclude_dirs=["node_modules", "vendor/generated", "cache[1]"],
        ),
        context=ToolExecutionContext(workspace=tmp_path),
    )
    assert not result.is_error
    paths = {line.replace("\\", "/").removeprefix("./") for line in result.content.splitlines()}
    assert paths == set(kept)


async def test_exclusions_do_not_reject_files_with_the_same_name_or_explicit_targets(
    tmp_path, grep_tool
):
    _write(tmp_path, "src/cache")
    _write(tmp_path, "cache/hidden.txt")
    context = ToolExecutionContext(workspace=tmp_path)
    result = await grep_tool.execute(
        _call(pattern="needle", exclude_dirs=["cache"]), context=context
    )
    assert "src/cache" in result.content.replace("\\", "/")
    assert "hidden.txt" not in result.content
    result = await grep_tool.execute(
        _call(pattern="needle", path="cache/hidden.txt", exclude_dirs=["cache"]),
        context=context,
    )
    assert not result.is_error and "hidden.txt" in result.content


@pytest.mark.parametrize("directories", [None, "cache", [""], [1], [".."], ["/tmp"], ["C:\\temp"]])
async def test_invalid_exclusions_are_rejected_before_search(tmp_path, grep_tool, directories):
    context = ToolExecutionContext(workspace=tmp_path)
    context.run_process = AsyncMock()
    with pytest.raises(ValueError, match="exclude_dirs"):
        await grep_tool.execute(_call(pattern="needle", exclude_dirs=directories), context=context)
    context.run_process.assert_not_called()


async def test_grep_does_not_access_an_excluded_directory(tmp_path, monkeypatch):
    _write(tmp_path, "cache/deep/skip.txt")
    _write(tmp_path, "src/kept.txt")
    real_scandir = os.scandir

    def scan(path):
        assert path != tmp_path / "cache"
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scan)
    result = await registration.builtin_grep_tool(None).execute(
        _call(pattern="needle", include_ignored=True, exclude_dirs=["cache/"]),
        context=ToolExecutionContext(workspace=tmp_path),
    )
    assert result.content.replace("\\", "/") == "src/kept.txt"


async def test_content_counts_remain_exact_after_collection_cap(tmp_path):
    _write(tmp_path, "many.txt", "needle\n" * 20_003)
    result = await registration.builtin_grep_tool(None).execute(
        _call(pattern="needle", output_mode="content", offset=19_998, head_limit=5),
        context=ToolExecutionContext(workspace=tmp_path),
    )
    assert result.structured["total"] == 20_003
    assert result.structured["truncated"] is True
    assert [match["line"] for match in result.structured["matches"]] == [19_999, 20_000]
    assert "refine the pattern" in result.content


@pytest.mark.parametrize("pattern", ["needle", "need.e", "^needle$", "^", "\\n", "\u2028"])
@pytest.mark.parametrize("multiline", [False, True])
async def test_python_modes_agree_on_matching_files_and_exact_line_counts(
    tmp_path, pattern, multiline
):
    texts = {"empty.txt": "", "one.txt": "needle\r\nNEEDLE\n", "two.txt": "x\u2028needle\n"}
    for name, text in texts.items():
        _write(tmp_path, name, text)
    context = ToolExecutionContext(workspace=tmp_path)
    tool = registration.builtin_grep_tool(None)
    results = {
        mode: await tool.execute(
            _call(pattern=pattern, multiline=multiline, output_mode=mode), context=context
        )
        for mode in ("content", "files_with_matches", "count_matches")
    }
    content = results["content"].structured
    expected_files = {item["path"] for item in content.get("matches", [])}
    assert set(results["files_with_matches"].structured.get("files", [])) == expected_files
    assert results["count_matches"].structured["total"] == content["total"]
    if not multiline:
        regex = re.compile(pattern)
        expected_total = sum(
            bool(regex.search(line)) for text in texts.values() for line in text.splitlines()
        )
        assert content["total"] == expected_total
