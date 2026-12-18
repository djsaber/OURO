"""Python Grep tool, content matching, and result presentation."""

from __future__ import annotations

import os
import re
from bisect import bisect_right
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field

from ouro.tools.base import ToolExecutionContext, ToolInvocation, ToolResult
from ouro.tools.builtin.common import BuiltinArguments, JsonInteger, _json_integer, _tool_result
from ouro.tools.builtin.search.files import (
    _MAX_SEARCHABLE_FILE_BYTES,
    DirectoryExclusions,
    FileEntry,
    _matches_any,
    _path_arg,
    _translate,
    is_sensitive_file,
    iter_files,
)

_DEFAULT_HEAD_LIMIT = 250


_BINARY_SNIFF_BYTES = 8 * 1_024


_MAX_COLLECTED_MATCHES = 20_000


_FILE_TYPES: dict[str, tuple[str, ...]] = {
    "c": ("*.c", "*.h"),
    "cpp": ("*.cpp", "*.cc", "*.cxx", "*.hpp", "*.hh", "*.hxx"),
    "css": ("*.css",),
    "go": ("*.go",),
    "html": ("*.html", "*.htm"),
    "java": ("*.java",),
    "js": ("*.js", "*.jsx", "*.mjs", "*.cjs"),
    "json": ("*.json",),
    "md": ("*.md", "*.markdown"),
    "py": ("*.py", "*.pyi"),
    "rust": ("*.rs",),
    "sh": ("*.sh", "*.bash", "*.zsh"),
    "sql": ("*.sql",),
    "toml": ("*.toml",),
    "ts": ("*.ts", "*.tsx", "*.mts", "*.cts"),
    "txt": ("*.txt",),
    "xml": ("*.xml",),
    "yaml": ("*.yaml", "*.yml"),
}


GREP_DESCRIPTION = (
    "Search file contents by regex (or literal text with fixed_strings). Includes hidden files. "
    "Skips .env, .env.*, binary or unreadable files and files over 32 MiB. Directory searches "
    "skip symlinks and VCS metadata."
)


class _GrepArguments(BuiltinArguments):
    pattern: str = Field(
        min_length=1,
        description="Regular expression to search for. Use fixed_strings for literal text.",
    )
    path: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "File or directory. Omit to search the workspace. Required without a workspace. "
            "An explicit file bypasses ignore rules and glob/type filters."
        ),
    )
    glob: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Case-sensitive glob intersected with type and ignore rules. '*.ts' matches basenames; "
            "patterns containing / match paths relative to path, e.g. 'src/**/*.ts'."
        ),
    )
    file_type: str | None = Field(
        default=None,
        alias="type",
        min_length=1,
        description=(
            "File type: c, cpp, css, go, "
            "html, java, js, json, md, py, rust, sh, sql, toml, ts, txt, xml, yaml."
        ),
    )
    output_mode: Literal["content", "files_with_matches", "count_matches"] = Field(
        default="files_with_matches",
        description=(
            "files_with_matches lists newest files first. content returns path:line:text and "
            "context. count_matches counts matching lines per file and in total."
        ),
    )
    context: Annotated[int, Field(ge=0), BeforeValidator(_json_integer)] | None = Field(
        default=None,
        alias="-C",
        description="Lines on both sides of each match in content mode.",
    )
    ignore_case: bool = Field(
        default=False,
        alias="-i",
        description="Case-insensitive search.",
    )
    fixed_strings: bool = Field(
        default=False,
        description="Match pattern literally instead of as a regular expression.",
    )
    head_limit: JsonInteger = Field(
        default=_DEFAULT_HEAD_LIMIT,
        ge=0,
        description=(
            "Page size in matching lines (content) or files. 0 removes the page limit. "
            "At most 20,000 matching lines are collected."
        ),
    )
    offset: JsonInteger = Field(
        default=0,
        ge=0,
        description="Entries to skip before the page.",
    )
    include_ignored: bool = Field(
        default=False,
        description="Include files excluded by .gitignore, .ignore or .rgignore.",
    )
    multiline: bool = Field(
        default=False,
        description="Allow matches across lines and let . match newlines.",
    )
    exclude_dirs: list[Annotated[str, Field(min_length=1)]] = Field(
        default_factory=list,
        description=(
            "Skip directory names at any depth or paths relative to the search root, even "
            "with include_ignored. Case-sensitive literals, e.g. node_modules or vendor/generated."
        ),
    )


def _grep(invocation: ToolInvocation, context: ToolExecutionContext) -> ToolResult:
    arguments = _GrepArguments.model_validate(invocation.arguments)
    target = _path_arg(arguments.path, context)
    pattern = re.escape(arguments.pattern) if arguments.fixed_strings else arguments.pattern
    entries: Iterable[FileEntry]
    exclusions = DirectoryExclusions.parse(arguments.exclude_dirs)
    file_filter = (
        build_file_filter(arguments.glob, arguments.file_type) if target.is_dir() else None
    )
    try:
        explicit = target.is_file()
        if explicit:
            if is_sensitive_file(target.name):
                raise ValueError("Grep does not search sensitive files such as .env.")
            entries = (FileEntry(path=target, relative=target.name, mtime=target.stat().st_mtime),)
        elif target.is_dir():
            entries = iter_files(
                target,
                include_ignored=arguments.include_ignored,
                check_cancelled=context.raise_if_aborted,
                file_filter=file_filter,
                exclude_dirs=exclusions,
            )
        else:
            raise ValueError(f"search path is not a file or directory: {target}")
        regex = _compile_search_regex(
            pattern, ignore_case=arguments.ignore_case, multiline=arguments.multiline
        )
        result = _search_entries(entries, regex, arguments, context.raise_if_aborted, explicit)
    except (OSError, ValueError) as error:
        return _tool_result(invocation, content=str(error), is_error=True)
    return _render_grep(invocation, result, arguments)


def _render_grep(
    invocation: ToolInvocation,
    result: GrepResult,
    arguments: _GrepArguments,
) -> ToolResult:
    output_mode = arguments.output_mode
    head_limit = arguments.head_limit
    offset = arguments.offset
    if result.total == 0:
        return _tool_result(
            invocation,
            content="No matches found.",
            structured={"kind": "grep", "mode": output_mode, "total": 0},
        )
    if output_mode == "files_with_matches":
        return _render_files_with_matches(
            invocation,
            result,
            head_limit=head_limit,
            offset=offset,
        )
    if output_mode == "count_matches":
        return _render_count_matches(
            invocation,
            result,
            head_limit=head_limit,
            offset=offset,
        )
    return _render_content(
        invocation,
        result,
        head_limit=head_limit,
        offset=offset,
    )


def _render_files_with_matches(
    invocation: ToolInvocation,
    result: GrepResult,
    *,
    head_limit: int,
    offset: int,
) -> ToolResult:
    ranked = sorted(
        result.file_counts,
        key=lambda item: (-item.entry.mtime, item.entry.relative),
    )
    page = _page(ranked, head_limit=head_limit, offset=offset)
    content = "\n".join(item.entry.relative for item in page)
    return _tool_result(
        invocation,
        content=content,
        structured={
            "kind": "grep",
            "mode": "files_with_matches",
            "files": [item.entry.relative for item in page],
            "total_files": len(ranked),
        },
    )


def _render_count_matches(
    invocation: ToolInvocation,
    result: GrepResult,
    *,
    head_limit: int,
    offset: int,
) -> ToolResult:
    counts = sorted(result.file_counts, key=lambda item: item.entry.relative)
    page = _page(counts, head_limit=head_limit, offset=offset)
    lines = [f"Found {result.total} matches in {len(counts)} files."]
    lines.extend(f"{item.entry.relative}:{item.count}" for item in page)
    return _tool_result(
        invocation,
        content="\n".join(lines),
        structured={
            "kind": "grep",
            "mode": "count_matches",
            "total": result.total,
            "files": [{"path": item.entry.relative, "count": item.count} for item in page],
        },
    )


def _render_content(
    invocation: ToolInvocation,
    result: GrepResult,
    *,
    head_limit: int,
    offset: int,
) -> ToolResult:
    page = result.matches
    lines: list[str] = []
    for entry_matches in _group_by_file(page):
        lines.extend(_render_file_block(entry_matches))
    emitted = offset + len(page)
    if emitted < min(result.total, _MAX_COLLECTED_MATCHES):
        limit_note = head_limit if head_limit > 0 else len(page)
        lines.append(
            f"Results truncated to {limit_note} lines (total: {result.total}). "
            f"Use offset={emitted} to see more."
        )
    if result.collection_capped:
        lines.append("Result collection stopped early; refine the pattern to narrow the search.")
    return _tool_result(
        invocation,
        content="\n".join(lines),
        structured={
            "kind": "grep",
            "mode": "content",
            "matches": [
                {"path": match.entry.relative, "line": match.number, "text": match.text}
                for match in page
            ],
            "total": result.total,
            "truncated": emitted < result.total,
        },
    )


def _group_by_file(matches: tuple[MatchedLine, ...] | list[MatchedLine]):
    groups: list[tuple[FileEntry, list[MatchedLine]]] = []
    for match in matches:
        if not groups or groups[-1][0].relative != match.entry.relative:
            groups.append((match.entry, []))
        groups[-1][1].append(match)
    return groups


def _render_file_block(
    group: tuple[FileEntry, list[MatchedLine]],
) -> list[str]:
    entry, matches = group
    records: dict[int, tuple[str, str]] = {}
    for match in matches:
        for number, text in match.context:
            records.setdefault(number, ("context", text))
        records[match.number] = ("match", match.text)

    lines: list[str] = []
    previous: int | None = None
    for number in sorted(records):
        if previous is not None and number > previous + 1:
            lines.append("--")
        kind, text = records[number]
        separator = ":" if kind == "match" else "-"
        lines.append(f"{entry.relative}{separator}{number}{separator}{text}")
        previous = number
    return lines


def _page(items, *, head_limit: int, offset: int):
    if offset >= len(items):
        return ()
    return tuple(items[offset : offset + head_limit if head_limit > 0 else None])


@dataclass(frozen=True)
class MatchedLine:
    entry: FileEntry
    number: int
    text: str
    context: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True)
class FileMatchCount:
    entry: FileEntry
    count: int


@dataclass(frozen=True)
class GrepResult:
    matches: tuple[MatchedLine, ...]
    total: int
    collection_capped: bool
    file_counts: tuple[FileMatchCount, ...]


@dataclass(frozen=True)
class NameGlob:
    """Compiled ripgrep-style ``--glob`` filter.

    A pattern without a path separator matches only the file basename; a
    pattern containing one is matched against the file's full POSIX path.
    """

    matchers: tuple[re.Pattern[str], ...]
    anchored: bool


def compile_name_glob(pattern: str) -> NameGlob:
    return NameGlob(matchers=_translate(pattern), anchored="/" in pattern)


def supported_file_types() -> tuple[str, ...]:
    return tuple(sorted(_FILE_TYPES))


def compile_type_filter(file_type: str) -> tuple[re.Pattern[str], ...]:
    patterns = _FILE_TYPES.get(file_type)
    if patterns is None:
        supported = ", ".join(supported_file_types())
        raise ValueError(f"unsupported file type '{file_type}' (supported: {supported})")
    compiled: list[re.Pattern[str]] = []
    for pattern in patterns:
        compiled.extend(_translate(pattern))
    return tuple(compiled)


def build_file_filter(
    glob: str | None,
    file_type: str | None,
) -> Callable[[str], bool] | None:
    """Build the canonical glob/type intersection filter over root-relative POSIX paths."""

    name_filter = compile_name_glob(glob) if glob is not None else None
    type_filter = compile_type_filter(file_type) if file_type is not None else None
    if name_filter is None and type_filter is None:
        return None

    def file_filter(relative: str) -> bool:
        name = relative.rsplit("/", 1)[-1]
        return (
            name_filter is None
            or _matches_any(
                name_filter.matchers,
                relative if name_filter.anchored else name,
            )
        ) and (type_filter is None or _matches_any(type_filter, name))

    return file_filter


def _content_window(arguments: _GrepArguments) -> range:
    """Zero-based match positions to retain across files, in path traversal order."""
    end = (
        arguments.offset + arguments.head_limit if arguments.head_limit else _MAX_COLLECTED_MATCHES
    )
    return range(min(arguments.offset, _MAX_COLLECTED_MATCHES), min(end, _MAX_COLLECTED_MATCHES))


def _content_lines(
    entry: FileEntry, numbers: Iterable[int], line_at: Callable[[int], str], last: int, span: int
) -> Iterator[MatchedLine]:
    """Copy each context line at most once, including adjacent hits outside this page."""
    previous_end = 0
    for number in numbers:
        start = max(previous_end + 1, number - span)
        end = min(last, number + span)
        context = (
            tuple((i, line_at(i)) for i in range(start, end + 1) if i != number) if span else ()
        )
        yield MatchedLine(entry=entry, number=number, text=line_at(number), context=context)
        previous_end = end


def _search_entries(
    entries: Iterable[FileEntry],
    regex: re.Pattern[str],
    arguments: _GrepArguments,
    check_cancelled: Callable[[], None],
    explicit_target: bool,
) -> GrepResult:
    multiline = arguments.multiline
    collect_content = arguments.output_mode == "content"
    stop_after_first = arguments.output_mode == "files_with_matches"
    window = _content_window(arguments)
    if collect_content:
        # Match ripgrep --sort path before applying the page window.
        entries = sorted(entries, key=lambda item: item.relative.split("/"))
    matches: list[MatchedLine] = []
    file_counts: list[FileMatchCount] = []
    total = 0
    literal = _literal_pattern(regex) if not multiline else None
    literal_exists = (
        stop_after_first
        and literal is not None
        and literal != ""
        and not any(char in literal for char in "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")
    )
    for entry in entries:
        check_cancelled()
        text = (
            _read_searchable_text(entry.path, required=True)
            if explicit_target
            else _read_searchable_text(entry.path)
        )
        check_cancelled()
        if text is None:
            continue
        if literal is not None and literal not in text:
            continue
        if literal_exists:
            file_counts.append(FileMatchCount(entry=entry, count=1))
            total += 1
            continue
        lines = text.splitlines()
        numbers = _matched_line_numbers(lines, regex, multiline=multiline, literal=literal)
        count = 0
        if stop_after_first:
            count = int(next(numbers, None) is not None)
        elif collect_content:
            skipped = max(0, window.start - total)
            count = sum(1 for _ in islice(numbers, skipped))
            page = islice(numbers, max(0, window.stop - total - count))

            def line_at(number: int, source: list[str] = lines) -> str:
                return source[number - 1]

            for match in _content_lines(entry, page, line_at, len(lines), arguments.context or 0):
                matches.append(match)
                count += 1
            count += sum(1 for _ in numbers)
        elif not multiline:
            count = (
                sum(literal in line for line in lines)
                if literal is not None
                else sum(regex.search(line) is not None for line in lines)
            )
        else:
            count = sum(1 for _ in numbers)
        if count and not collect_content:
            file_counts.append(FileMatchCount(entry=entry, count=count))
        total += count
    return GrepResult(
        matches=tuple(matches),
        total=total,
        collection_capped=collect_content and total > _MAX_COLLECTED_MATCHES,
        file_counts=tuple(file_counts),
    )


def _compile_search_regex(pattern: str, *, ignore_case: bool, multiline: bool) -> re.Pattern[str]:
    flags = re.IGNORECASE if ignore_case else 0
    if multiline:
        flags |= re.MULTILINE | re.DOTALL
    try:
        return re.compile(pattern, flags)
    except re.error as exc:
        raise ValueError(f"invalid regular expression: {exc}") from exc


def _matched_line_numbers(
    lines: list[str],
    regex: re.Pattern[str],
    *,
    multiline: bool,
    literal: str | None,
) -> Iterator[int]:
    if not multiline:
        if literal is not None:
            yield from (index + 1 for index, line in enumerate(lines) if literal in line)
        else:
            search = regex.search
            yield from (index + 1 for index, line in enumerate(lines) if search(line) is not None)
        return
    if not lines:
        return
    offsets = _line_start_offsets(lines)
    emitted = 0
    text = "\n".join(lines)
    for hit in regex.finditer(text):
        first = bisect_right(offsets, hit.start())
        last = bisect_right(offsets, max(hit.start(), hit.end() - 1))
        yield from range(max(first, emitted + 1), last + 1)
        emitted = max(emitted, last)


def _literal_pattern(regex: re.Pattern[str]) -> str | None:
    if regex.flags & re.IGNORECASE or any(char in r".\^$*+?{}[]|()" for char in regex.pattern):
        return None
    return regex.pattern


def _line_start_offsets(lines: list[str]) -> list[int]:
    offsets: list[int] = []
    position = 0
    for line in lines:
        offsets.append(position)
        position += len(line) + 1
    return offsets


def _read_searchable_text(path: Path, *, required: bool = False) -> str | None:
    """Decode a file as UTF-8 text, returning ``None`` for binary or unreadable files."""

    try:
        with path.open("rb") as stream:
            if os.fstat(stream.fileno()).st_size > _MAX_SEARCHABLE_FILE_BYTES:
                return None
            head = stream.read(_BINARY_SNIFF_BYTES)
            if len(head) > _MAX_SEARCHABLE_FILE_BYTES or b"\x00" in head:
                return None
            content = bytearray(head)
            while chunk := stream.read(64 * 1024):
                content.extend(chunk)
                if len(content) > _MAX_SEARCHABLE_FILE_BYTES:
                    return None
        return content.decode("utf-8", errors="replace")
    except OSError:
        if required:
            raise
        return None
