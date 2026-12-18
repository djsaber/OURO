"""Native ripgrep accelerator sharing the canonical Grep contract."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any, Literal

from ouro.tools.base import ProcessResult, ToolExecutionContext, ToolInvocation, ToolResult
from ouro.tools.builtin.common import _tool_result
from ouro.tools.builtin.search.files import (
    _MAX_SEARCHABLE_FILE_BYTES,
    DirectoryExclusions,
    FileEntry,
    _path_arg,
    is_sensitive_file,
)
from ouro.tools.builtin.search.grep import (
    _MAX_COLLECTED_MATCHES,
    FileMatchCount,
    GrepResult,
    MatchedLine,
    _content_lines,
    _content_window,
    _GrepArguments,
    _render_grep,
    build_file_filter,
)

_RIPGREP_TIMEOUT_SECONDS = 30.0


def _ripgrep_arguments(
    executable: str,
    arguments: _GrepArguments,
    target: Path,
    exclusions: DirectoryExclusions,
) -> list[str]:
    argv = [
        executable,
        "--json",
        "--crlf",
        "--no-config",
        "--hidden",
        "--no-follow",
        "--max-filesize",
        str(_MAX_SEARCHABLE_FILE_BYTES),
        "--no-require-git",
        "--no-ignore-parent",
        "--no-ignore-global",
        "--no-ignore-exclude",
    ]
    if arguments.include_ignored:
        argv.append("--no-ignore")
    if arguments.fixed_strings:
        argv.append("--fixed-strings")
    if arguments.ignore_case:
        argv.append("-i")
    if arguments.multiline:
        argv += ["--multiline", "--multiline-dotall"]
    if arguments.output_mode == "files_with_matches":
        argv += ["--max-count", "1"]
    elif arguments.output_mode == "content":
        argv += ["--sort", "path"]
        if arguments.context:
            argv += ["-C", str(arguments.context)]
    if target.is_dir():
        for excluded in (".env", ".env.*", ".git", ".hg", ".svn"):
            argv += ["--glob", f"!{excluded}"]
        for values, prefix in ((exclusions.names, "**/"), (exclusions.paths, "/")):
            for value in sorted(values):
                escaped = "".join("\\" + char if char in "\\*?[]{}" else char for char in value)
                argv += ["--glob", f"!{prefix}{escaped}/**"]
    return [*argv, "-e", arguments.pattern, "--", "." if target.is_dir() else f"./{target.name}"]


def _rg_text(field: dict[str, Any]) -> str:
    if "text" in field and isinstance(field["text"], str):
        return field["text"]
    if "bytes" in field and isinstance(field["bytes"], str):
        return base64.b64decode(field["bytes"]).decode("utf-8", errors="replace")
    return ""


class _RipgrepCollector:
    """Parse ripgrep --json events into the canonical GrepResult structure."""

    def __init__(self, target: Path, arguments: _GrepArguments) -> None:
        self._target = target
        self._is_dir = target.is_dir()
        self._file_filter = (
            build_file_filter(arguments.glob, arguments.file_type) if self._is_dir else None
        )
        self._mode = arguments.output_mode
        self._window = _content_window(arguments)
        self._span = arguments.context or 0
        self._pending = bytearray()
        self._entry: FileEntry | None = None
        self._numbers: list[int] = []
        self._lines: dict[int, str] = {}
        self._seen = 0
        self._matches: list[MatchedLine] = []
        self._file_counts: list[FileMatchCount] = []
        self._total = 0

    def feed_bytes(self, chunk: bytes) -> None:
        self._pending.extend(chunk)
        start = 0
        while (end := self._pending.find(b"\n", start)) >= 0:
            self._consume_line(self._pending[start:end])
            start = end + 1
        del self._pending[:start]

    def finish(self) -> GrepResult:
        if self._pending:
            self._consume_line(self._pending)
        return GrepResult(
            matches=tuple(self._matches),
            total=self._total,
            collection_capped=self._mode == "content" and self._total > _MAX_COLLECTED_MATCHES,
            file_counts=tuple(self._file_counts),
        )

    def _consume_line(self, line: bytearray) -> None:
        event = json.loads(line)
        kind, data = event["type"], event["data"]
        if kind == "begin":
            relative = _rg_text(data["path"]).replace("\\", "/").removeprefix("./")
            if self._file_filter and not self._file_filter(relative):
                return
            path = self._target / relative if self._is_dir else self._target
            try:
                mtime = path.stat().st_mtime if self._mode == "files_with_matches" else 0.0
            except OSError:
                mtime = 0.0
            self._entry = FileEntry(
                path=path, relative=relative if self._is_dir else path.name, mtime=mtime
            )
        elif self._entry is not None and kind == "end":
            if data["binary_offset"] is None:
                count = 1 if self._mode == "files_with_matches" else data["stats"]["matched_lines"]
                if self._mode != "content":
                    self._file_counts.append(FileMatchCount(entry=self._entry, count=count))
                self._total += count
                if self._numbers:
                    self._matches.extend(
                        _content_lines(
                            self._entry,
                            self._numbers,
                            self._lines.__getitem__,
                            max(self._lines),
                            self._span,
                        )
                    )
            self._entry = None
            self._numbers.clear()
            self._lines.clear()
            self._seen = 0
        elif self._entry is not None and self._mode == "content" and kind in ("match", "context"):
            # Keep just this page and the neighboring lines needed by its context.
            if self._total >= self._window.stop:
                return
            for number, text in enumerate(
                _rg_text(data["lines"]).splitlines() or [""], data["line_number"]
            ):
                position = self._total + self._seen
                if self._window.start - self._span <= position < self._window.stop + self._span:
                    self._lines[number] = text
                if kind == "match":
                    if position in self._window:
                        self._numbers.append(number)
                    self._seen += 1


async def _execute_ripgrep(
    executable: str,
    arguments: _GrepArguments,
    invocation: ToolInvocation,
    context: ToolExecutionContext,
) -> ToolResult:
    context.raise_if_aborted()
    exclusions = DirectoryExclusions.parse(arguments.exclude_dirs)
    target = _path_arg(arguments.path, context)
    if not target.is_file() and not target.is_dir():
        return _tool_result(
            invocation, content=f"search path is not a file or directory: {target}", is_error=True
        )
    if target.is_file() and is_sensitive_file(target.name):
        return _tool_result(
            invocation,
            content="Grep does not search sensitive files such as .env.",
            is_error=True,
        )
    collector = _RipgrepCollector(target, arguments)
    if target.is_file() and target.stat().st_size > _MAX_SEARCHABLE_FILE_BYTES:
        result = ProcessResult("", "", 1)
    else:

        async def on_output(stream: Literal["stdout", "stderr"], chunk: bytes) -> None:
            context.raise_if_aborted()
            if stream == "stdout":
                collector.feed_bytes(chunk)

        result = await context.run_process(
            _ripgrep_arguments(executable, arguments, target, exclusions),
            cwd=target if target.is_dir() else target.parent,
            timeout_seconds=_RIPGREP_TIMEOUT_SECONDS,
            on_output=on_output,
        )
    if result.timed_out:
        return _tool_result(invocation, content="Search timed out.", is_error=True)
    if result.returncode not in (0, 1):
        message = result.stderr.strip() or f"Grep failed with exit code {result.returncode}."
        return _tool_result(invocation, content=message, is_error=True)
    return _render_grep(invocation, collector.finish(), arguments)
