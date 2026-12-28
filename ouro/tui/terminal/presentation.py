"""Theme-aware Markdown, tool activity and input labels."""

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache
from itertools import dropwhile
from typing import TYPE_CHECKING, Literal, Protocol

from rich.console import Console, ConsoleOptions, JustifyMethod, RenderResult
from rich.segment import Segment

from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TuiTheme
from ouro.tui.terminal.wrapping import ProseText

if TYPE_CHECKING:
    from pydantic import JsonValue
    from rich.markdown import Markdown

    class ToolActivity(Protocol):
        @property
        def name(self) -> str: ...
        @property
        def arguments(self) -> dict[str, JsonValue]: ...
        @property
        def result_data(self) -> dict[str, JsonValue]: ...


_LOG = logging.getLogger(__name__)


@cache
def _markdown_type() -> type[Markdown]:
    """Keep the Markdown parser off input-only paths."""
    from rich.markdown import (
        CodeBlock,
        Heading,
        HorizontalRule,
        MarkdownContext,
        Paragraph,
        TableDataElement,
        TableElement,
    )
    from rich.markdown import Markdown as RichMarkdown
    from rich.rule import Rule
    from rich.syntax import Syntax
    from rich.table import Table

    class _Paragraph(Paragraph):
        def on_enter(self, context: MarkdownContext) -> None:
            super().on_enter(context)
            self.text = ProseText.from_text(self.text)

    class _Heading(Heading):
        def on_enter(self, context: MarkdownContext) -> None:
            super().on_enter(context)
            self.text = ProseText.from_text(self.text)

    class _TableCell(TableDataElement):
        def __init__(self, justify: JustifyMethod) -> None:
            super().__init__(justify)
            self.content = ProseText.from_text(self.content)

    class _Table(TableElement):
        def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
            for renderable in super().__rich_console__(console, options):
                if isinstance(renderable, Table):
                    renderable.show_edge = False
                yield renderable

    class _CodeBlock(CodeBlock):
        def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
            for renderable in super().__rich_console__(console, options):
                if isinstance(renderable, Syntax):
                    renderable.padding = (0, 1)
                yield renderable

    class _HorizontalRule(HorizontalRule):
        def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
            yield Rule(characters="-", style="markdown.hr")

    class _ProseMarkdown(RichMarkdown):
        elements = {
            **RichMarkdown.elements,
            "paragraph_open": _Paragraph,
            "heading_open": _Heading,
            "fence": _CodeBlock,
            "code_block": _CodeBlock,
            "hr": _HorizontalRule,
            "table_open": _Table,
            "td_open": _TableCell,
            "th_open": _TableCell,
        }

    return _ProseMarkdown


@dataclass(frozen=True, slots=True)
class _AssistantMarkdown:
    source: str
    theme: TuiTheme

    def __rich_console__(
        self,
        console: Console,
        options: ConsoleOptions,
    ) -> RenderResult:
        try:
            renderer = _markdown_type()
            markdown = renderer(
                self.source,
                # Rich passes code_theme directly to Syntax, which accepts a SyntaxTheme.
                code_theme=self.theme.syntax_theme(),  # type: ignore[arg-type]
                style=self.theme.text_emphasis,
            )
            with console.use_theme(self.theme.rich_theme()):
                separator = Segment.line()
                segments = console.render(markdown, options)
                yield from dropwhile(lambda segment: segment == separator, segments)
        except Exception as exc:
            _LOG.warning(
                "Could not render assistant Markdown (%s)",
                type(exc).__name__,
            )
            yield ProseText(self.source, style=self.theme.text_emphasis)


def assistant_markdown(text: str, theme: TuiTheme) -> _AssistantMarkdown:
    """Build the single assistant Markdown projection used by every render path."""

    return _AssistantMarkdown(text, theme)


ToolLineState = Literal["pending", "active", "done", "muted"]
ToolTextTone = Literal["default", "muted", "added", "removed"]

_COMMAND_TOOLS = frozenset({"bash", "commandprompt", "powershell", "sh"})
_MAX_TODO_LINES = 12


@dataclass(frozen=True, slots=True)
class ToolPresentationPart:
    text: str
    tone: ToolTextTone = "default"


@dataclass(frozen=True, slots=True)
class ToolPresentationLine:
    marker: str
    parts: tuple[ToolPresentationPart, ...]
    state: ToolLineState = "muted"

    @property
    def text(self) -> str:
        return "".join(part.text for part in self.parts)


@dataclass(frozen=True, slots=True)
class ToolPresentation:
    title: str | None = None
    summary: str | None = None
    lines: tuple[ToolPresentationLine, ...] = ()


def present_tool(
    tool: ToolActivity,
    *,
    theme: TuiTheme = DEFAULT_TUI_THEME,
) -> ToolPresentation:
    """Project canonical tool activity into compact, tool-aware display content."""

    name = tool.name.casefold()
    if name == "read":
        return _present_read(tool.arguments, tool.result_data, theme=theme)
    if name == "viewimage":
        return _present_view_image(tool.arguments, tool.result_data, theme=theme)
    if name == "write":
        return _present_write(tool.arguments, theme=theme)
    if name == "edit":
        return _present_edit(tool.arguments, theme=theme)
    if name in {"glob", "grep"}:
        return _present_search(tool.arguments, theme=theme)
    if name == "runcode":
        return _present_script(tool.arguments.get("code"), theme=theme, show_line_count=True)
    if name in _COMMAND_TOOLS:
        return _present_script(tool.arguments.get("command"), theme=theme)
    if name == "todolist":
        return _present_todos(tool.arguments, theme=theme)
    if name == "sendagentmessage":
        return _present_agent_message(tool.arguments)
    if name == "spawnagent":
        return _present_spawn_agent(tool.arguments, tool.result_data)
    return ToolPresentation()


def _present_agent_message(arguments: dict[str, JsonValue]) -> ToolPresentation:
    message = _non_blank_text(arguments.get("message"))
    if message is None:
        return ToolPresentation()
    return ToolPresentation(
        lines=(ToolPresentationLine("└", (ToolPresentationPart(" ".join(message.split())),)),)
    )


def _present_spawn_agent(
    arguments: dict[str, JsonValue],
    result: dict[str, JsonValue],
) -> ToolPresentation:
    nickname = _non_blank_text(arguments.get("nickname"))
    handle = result.get("handle")
    agent_name = _non_blank_text(handle.get("agent_name")) if isinstance(handle, dict) else None
    title = nickname or agent_name or _non_blank_text(arguments.get("agent_id")) or "Subagent"
    return ToolPresentation(title=title)


def _present_read(
    arguments: dict[str, JsonValue],
    result: dict[str, JsonValue],
    *,
    theme: TuiTheme,
) -> ToolPresentation:
    path = _path(arguments.get("path"))
    offset = _positive_int(result.get("offset")) or _positive_int(arguments.get("offset")) or 1
    line_count = _non_negative_int(result.get("line_count"))
    summary: str | None
    if line_count is not None:
        summary = "0 lines" if line_count == 0 else f"{offset} - {offset + line_count - 1} lines"
    else:
        limit = _positive_int(arguments.get("limit"))
        summary = f"{offset} - {offset + limit - 1} lines" if limit is not None else None
    return ToolPresentation(lines=_detail_line(path, summary, theme=theme))


def _present_view_image(
    arguments: dict[str, JsonValue],
    result: dict[str, JsonValue],
    *,
    theme: TuiTheme,
) -> ToolPresentation:
    width, height = _positive_int(result.get("width")), _positive_int(result.get("height"))
    resolution = f"{width} x {height}" if width is not None and height is not None else None
    return ToolPresentation(
        lines=_detail_line(_path(arguments.get("path")), resolution, theme=theme)
    )


def _present_write(arguments: dict[str, JsonValue], *, theme: TuiTheme) -> ToolPresentation:
    path = _path(arguments.get("path"))
    content = arguments.get("content")
    line_count = _text_line_count(content) if isinstance(content, str) else None
    mode = arguments.get("mode", "overwrite")
    detail = _text_parts(path)
    if detail and (line_count is not None or mode in {"create", "overwrite", "append"}):
        detail.append(ToolPresentationPart(theme.inline_separator, "muted"))
    if line_count is not None:
        detail.append(ToolPresentationPart(f"+{line_count}", "added"))
        detail.append(ToolPresentationPart(f" {_plural_noun(line_count, 'line')}", "muted"))
    if mode in {"create", "overwrite", "append"}:
        if line_count is not None:
            detail.append(ToolPresentationPart(theme.inline_separator, "muted"))
        detail.append(ToolPresentationPart(str(mode), "muted"))
    return ToolPresentation(
        lines=(ToolPresentationLine("└", tuple(detail)),) if detail else (),
    )


def _present_edit(arguments: dict[str, JsonValue], *, theme: TuiTheme) -> ToolPresentation:
    path = _path(arguments.get("path"))
    old = arguments.get("old")
    new = arguments.get("new")
    if not isinstance(old, str) or not isinstance(new, str):
        return ToolPresentation(lines=_detail_line(path, theme=theme))
    detail = _text_parts(path)
    if detail:
        detail.append(ToolPresentationPart(theme.inline_separator, "muted"))
    detail.extend(
        (
            ToolPresentationPart(f"+{_text_line_count(new)}", "added"),
            ToolPresentationPart(" ", "muted"),
            ToolPresentationPart(f"−{_text_line_count(old)}", "removed"),
            ToolPresentationPart(" lines", "muted"),
        )
    )
    if arguments.get("replace_all") is True:
        detail.append(ToolPresentationPart(f"{theme.inline_separator}replace all", "muted"))
    return ToolPresentation(lines=(ToolPresentationLine("└", tuple(detail)),))


def _present_search(arguments: dict[str, JsonValue], *, theme: TuiTheme) -> ToolPresentation:
    parts: list[ToolPresentationPart] = []
    for key, label in (("pattern", ""), ("path", ""), ("glob", "glob: "), ("type", "type: ")):
        value = arguments.get(key)
        if not isinstance(value, str) or not value:
            continue
        if parts:
            parts.append(ToolPresentationPart(theme.inline_separator, "muted"))
        parts.append(ToolPresentationPart(label + " ↵ ".join(value.splitlines())))
    return ToolPresentation(lines=(ToolPresentationLine("└", tuple(parts)),) if parts else ())


def _present_script(
    source: JsonValue | None, *, theme: TuiTheme, show_line_count: bool = False
) -> ToolPresentation:
    if not isinstance(source, str) or not source.strip():
        return ToolPresentation()
    lines = source.splitlines()
    preview = " ↵ ".join(filter(None, map(str.strip, lines)))
    count = len(lines)
    summary = f"{count} {_plural_noun(count, 'line')}" if show_line_count else None
    return ToolPresentation(lines=_detail_line(preview, summary, theme=theme))


def _present_todos(
    arguments: dict[str, JsonValue],
    *,
    theme: TuiTheme,
) -> ToolPresentation:
    raw_todos = arguments.get("todos")
    if not isinstance(raw_todos, list):
        return ToolPresentation()

    lines: list[ToolPresentationLine] = []
    done_count = 0
    valid_count = 0
    for raw in raw_todos:
        if not isinstance(raw, dict):
            continue
        title = raw.get("title")
        status = raw.get("status")
        if not isinstance(title, str) or status not in {"pending", "in_progress", "done"}:
            continue
        valid_count += 1
        marker: str
        state: ToolLineState
        if status == "done":
            done_count += 1
            marker, state = theme.completed_item_marker, "done"
        elif status == "in_progress":
            marker, state = theme.active_item_marker, "active"
        else:
            marker, state = theme.pending_item_marker, "pending"
        if len(lines) < _MAX_TODO_LINES:
            lines.append(ToolPresentationLine(marker, (ToolPresentationPart(title),), state))

    hidden_count = valid_count - len(lines)
    if hidden_count:
        lines.append(
            ToolPresentationLine(
                "…",
                (ToolPresentationPart(f"{hidden_count} more item(s)"),),
            )
        )
    summary = f"{done_count}/{valid_count} done" if valid_count else "empty"
    return ToolPresentation(summary=summary, lines=tuple(lines))


def _path(value: JsonValue | None) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return value


def _non_blank_text(value: JsonValue | None) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _text_parts(text: str | None) -> list[ToolPresentationPart]:
    return [ToolPresentationPart(text)] if text else []


def _detail_line(
    text: str | None,
    summary: str | None = None,
    *,
    theme: TuiTheme,
) -> tuple[ToolPresentationLine, ...]:
    parts = _text_parts(text)
    if summary:
        if parts:
            parts.append(ToolPresentationPart(theme.inline_separator, "muted"))
        parts.append(ToolPresentationPart(summary, "muted"))
    return (ToolPresentationLine("└", tuple(parts)),) if parts else ()


def _text_line_count(value: str) -> int:
    return len(value.splitlines()) if value else 0


def _non_negative_int(value: JsonValue | None) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _positive_int(value: JsonValue | None) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _plural_noun(count: int, noun: str) -> str:
    return noun if count == 1 else noun + "s"


@dataclass(frozen=True, slots=True, kw_only=True)
class ContextElement:
    """A removable composer context with a persistent label and an optional preview."""

    label: str
    preview: str


def reference_label(name: str) -> str:
    return f"@{name}"


def reference_labels(names: Iterable[str]) -> str:
    return " ".join(reference_label(name) for name in names)


def file_counts(uploads: int, references: int) -> str:
    return " · ".join(
        f"{count} {label}{'s' if count != 1 else ''}"
        for count, label in ((uploads, "attachment"), (references, "reference"))
        if count
    )


TOOL_APPROVAL_LABEL = "Tool approval"
MODEL_THINKING_LABEL = "Model thinking"

APPROVAL_MODE_LABELS = {
    "ask": "ask",
    "review": "review",
    "full_auto": "auto",
}

APPROVAL_DESCRIPTIONS = {
    "ask": "Ask before changes",
    "review": "Ask only for risky changes",
    "full_auto": "Run tools without asking",
}

PRESENCE_DESCRIPTIONS = {
    False: "Pause for approvals and questions",
    True: "Decline approvals; auto-answer questions",
}


def approval_status_label(mode: str, *, unattended: bool = False) -> str:
    """Compact status-bar label for the session approval state."""
    short = APPROVAL_MODE_LABELS.get(mode, mode)
    return f"{short}/away" if unattended else short


def approval_effect_summary(mode: str, *, unattended: bool = False) -> str:
    """Plain-language summary of what the active approval and presence combination does."""
    if mode == "full_auto" and unattended:
        return "Auto/away: tools run without asking; questions are handled automatically."
    if mode == "full_auto":
        return "Auto: tools run without asking; questions still wait for you."
    if mode == "review" and unattended:
        return "Review/away: safe additions run; risky calls are declined."
    if mode == "review":
        return "Review: safe additions run; risky calls ask first."
    if unattended:
        return "Ask/away: read-only tools run; changes are declined."
    return "Ask: read-only tools run; changes ask first."


PERMISSION_LABELS = {
    "default": "default",
    "allow": "allow",
    "ask": "ask",
    "deny": "deny",
    "unavailable": "unavailable",
}

TOOL_EFFECT_LABELS = {
    "read_only": "read-only",
    "state_changing": "write",
    "control": "control",
    "unknown": "unknown",
}

TOOL_POLICY_DESCRIPTIONS = {
    "allow": "Allow without asking",
    "ask": "Ask before running (except full_auto)",
    "deny": "Block in all modes",
}


def default_policy_description(
    *,
    effect: str | None = None,
    inherited_policy: str | None = None,
    inherited_source: Literal["plugin", "mcp"] | None = None,
) -> str:
    if inherited_policy:
        scope = "MCP server" if inherited_source == "mcp" else "plugin"
        return f"Inherit {scope} ({inherited_policy})"
    if effect == "read_only":
        return "Allow automatically (read-only)"
    if effect == "control":
        return "Allow automatically (control)"
    return "Follow session approval mode"


THINKING_LABELS = {
    "default": "Model default",
    "enabled": "On",
    "disabled": "Off",
    "minimal": "Minimal",
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "Very high",
    "max": "Maximum",
}

ACTIVITY_LABELS = {
    "starting": "Starting services",
    "loading_session": "Loading session",
    "idle": "Ready",
    "queued": "Queued",
    "preparing_model": "Preparing context",
    "waiting_model": "Waiting for model",
    "streaming_reasoning": "Thinking",
    "streaming_text": "Responding",
    "streaming_tool_call": "Preparing tool call",
    "waiting_approval": "Approval required",
    "waiting_user": "Input required",
    "waiting_child": "Waiting for subagent",
    "executing_tools": "Running tools",
    "compacting": "Compacting context",
    "forking": "Forking session",
    "cancelling": "Cancelling",
    "completed": "Ready",
    "aborted": "Aborted",
    "failed": "Failed",
    "paused": "Paused",
    "recoverable": "Recovery required",
}


def format_compact_count(value: int) -> str:
    for divisor, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if value >= divisor:
            scaled = value / divisor
            precision = 0 if scaled >= 100 else 1
            return f"{scaled:.{precision}f}{suffix}"
    return str(value)


BUSY_ACTIVITIES = {
    "starting",
    "loading_session",
    "queued",
    "preparing_model",
    "waiting_model",
    "streaming_reasoning",
    "streaming_text",
    "streaming_tool_call",
    "executing_tools",
    "compacting",
    "forking",
    "cancelling",
}
