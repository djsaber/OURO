"""History line rendering and entry layout helpers."""

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from rich.cells import cell_len
from rich.console import Console, ConsoleOptions, RenderableType, RenderResult
from rich.padding import Padding
from rich.segment import Segment
from rich.style import Style
from rich.text import Span, Text
from textual.events import Resize
from textual.geometry import Region, Size
from textual.selection import Selection
from textual.strip import Strip
from textual.widget import Widget

from ouro.tui.runtime.status import RunPresentation, format_duration
from ouro.tui.terminal.presentation import assistant_markdown, format_compact_count
from ouro.tui.terminal.rendering import RangeSelectionOnly
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TuiTheme, theme_for
from ouro.tui.terminal.wrapping import ProseText, wrap_plain_lines
from ouro.tui.workspace.conversation.history_models import (
    _FRAMED_MESSAGE_KINDS,
    CompactionPresentation,
    PreparedLine,
    ReasoningLayout,
    ToolActivityRenderer,
    _EntryRenderRequest,
    _PieceTag,
    _RenderedEntry,
)
from ouro.tui.workspace.conversation.markdown_stream import _BACKGROUND_MARKDOWN_CHARS

_HISTORY_ACTION = "ouro_history_action"
_LABEL_ACTION = "label"


_ACTION_STYLE = Style(meta={_HISTORY_ACTION: True})
_LABEL_STYLE = Style(meta={_HISTORY_ACTION: _LABEL_ACTION})


def materialize_line(line: PreparedLine) -> Strip:
    """Create the Textual strip only once a row reaches the viewport."""
    return Strip(line.segments, line.cell_length)


def _thought_label(
    reasoning_seconds: float | None,
    *,
    expanded: bool,
    theme: TuiTheme,
) -> Text:
    label = _reasoning_label_text(
        "Thought",
        reasoning_seconds,
        expanded=expanded,
        theme=theme,
    )
    label.stylize(_LABEL_STYLE)
    return label


def _reasoning_label_text(
    label: str,
    duration_seconds: float | None,
    *,
    expanded: bool,
    theme: TuiTheme = DEFAULT_TUI_THEME,
) -> Text:
    marker = theme.expanded_disclosure_marker if expanded else theme.collapsed_disclosure_marker
    title = f"{marker} {label}"
    duration = format_duration(duration_seconds) if duration_seconds is not None else None
    text = Text(title, style=Style(color=theme.text_lowlight))
    if duration is not None:
        text.append(
            theme.inline_separator,
            style=Style(color=theme.text_lowlight),
        )
        text.append(duration, style=Style(color=theme.text_lowlight))
    return text


@dataclass(frozen=True, slots=True)
class _MessageContent:
    """Share a literal text frame across user, harness and command messages."""

    text: str
    theme: TuiTheme
    created_at: datetime | None = None
    lowlight: bool = False
    reference_start: int | None = None
    source_label: str | None = None
    text_spans: tuple[Span, ...] = ()
    truncate_lines: bool = False

    def __rich_console__(
        self,
        console: Console,
        options: ConsoleOptions,
    ) -> RenderResult:
        top, right, bottom, left = (1, 2, 1, 2)
        frame_width = max(1, options.max_width)
        interior_width = frame_width - 1
        left_width = min(left, interior_width)
        right_width = min(right, interior_width - left_width)
        content_width = interior_width - left_width - right_width
        content_options = options.update_width(max(1, content_width))
        panel_style = Style(bgcolor=self.theme.panel) + _ACTION_STYLE
        content = ProseText(
            self.text if self.reference_start is None else self.text[: self.reference_start],
            style=self.theme.text_lowlight if self.lowlight else self.theme.text_emphasis,
        )
        content.spans.extend(self.text_spans)
        if self.reference_start is not None:
            content.append(self.text[self.reference_start :], style=self.theme.accent)
        if self.truncate_lines:
            content.expand_tabs(console.tab_size)
            style = console.get_style(content.style)
            segments = Segment.apply_style(content.render(console), style)
            lines = []
            suffix = "..."[:content_width]
            for line in Segment.split_lines(segments):
                if Segment.get_line_length(line) > content_width:
                    line = Segment.adjust_line_length(line, content_width - len(suffix), pad=False)
                    line.append(Segment(suffix, style))
                lines.append(line)
        else:
            lines = console.render_lines(content, content_options, pad=False)
        if self.created_at is not None:
            label = _format_user_message_timestamp(
                self.created_at, separator=self.theme.inline_separator
            )
            style = Style(color=self.theme.text_lowlight)
            if self.source_label is not None:
                label = self.theme.inline_separator.join((self.source_label, label))
                style += _LABEL_STYLE
            lines.extend(console.render_lines(Text(label, style=style), content_options, pad=False))
        border = Segment(
            "│",
            Style(color=self.theme.text_lowlight if self.lowlight else self.theme.accent)
            + _ACTION_STYLE,
        )

        def framed_line(line: list[Segment]) -> RenderResult:
            yield border
            yield Segment(" " * left_width, panel_style)
            if content_width:
                styled_line = list(Segment.apply_style(line, style=panel_style))
                yield from Segment.adjust_line_length(
                    styled_line,
                    content_width,
                    style=panel_style,
                )
            yield Segment(" " * right_width, panel_style)
            yield Segment.line()

        empty_line: list[Segment] = []
        for _ in range(top):
            yield from framed_line(empty_line)
        for line in lines:
            yield from framed_line(line)
        for _ in range(bottom):
            yield from framed_line(empty_line)


def _format_user_message_timestamp(
    created_at: datetime,
    *,
    now: datetime | None = None,
    separator: str = DEFAULT_TUI_THEME.inline_separator,
) -> str:
    """Format a message instant in the viewer's local time zone."""

    local_now = now or datetime.now().astimezone()
    local_created_at = created_at.astimezone(local_now.tzinfo)
    time_label = f"{local_created_at.hour:02d}:{local_created_at.minute:02d}"
    if local_created_at.date() == local_now.date():
        return time_label
    date_label = f"{local_created_at.year}/{local_created_at.month}/{local_created_at.day}"
    return f"{date_label}{separator}{time_label}"


def _highlight_message_row(line: Strip, *, label: bool, theme: TuiTheme) -> Strip:
    """Paint an interactive label or message panel without laying out the entry again."""
    hover = Style(color=theme.text_highlight) if label else Style(bgcolor=theme.highlight)
    segments = []
    for segment in line:
        style = segment.style
        if (
            style is not None
            and style.meta.get(_HISTORY_ACTION)
            and (style.meta[_HISTORY_ACTION] == _LABEL_ACTION if label else style.bgcolor)
        ):
            segment = Segment(segment.text, style + hover, segment.control)
        segments.append(segment)
    return Strip(segments, line.cell_length)


def _apply_selection_style(
    strip: Strip,
    start: int,
    end: int,
    style: Style,
) -> Strip:
    """Apply a character-indexed selection style without losing Rich segments."""

    text_length = len(strip.text.rstrip())
    start = min(max(0, start), text_length)
    end = text_length if end < 0 else min(max(0, end), text_length)
    if end <= start:
        return strip

    segments: list[Segment] = []
    position = 0
    for segment in strip:
        if segment.control:
            segments.append(segment)
            continue

        text = segment.text
        segment_end = position + len(text)
        selected_start = max(start, position)
        selected_end = min(end, segment_end)
        if selected_start >= selected_end:
            segments.append(segment)
        else:
            local_start = selected_start - position
            local_end = selected_end - position
            if local_start:
                segments.append(Segment(text[:local_start], segment.style))
            selected_style = style if segment.style is None else segment.style + style
            segments.append(Segment(text[local_start:local_end], selected_style))
            if local_end < len(text):
                segments.append(Segment(text[local_end:], segment.style))
        position = segment_end
    return Strip(segments, strip.cell_length)


def _render_stream_line(
    line: str, *, width: int, theme: TuiTheme, plain: bool, right_gutter: int = 0
) -> PreparedLine:
    """Decorate an already wrapped line without asking Rich to wrap it again."""
    style = Style(color=theme.text_emphasis if plain else theme.text_lowlight, italic=not plain)
    segments = [Segment(line, style)]
    if not plain:
        segments[:0] = [Segment("│", Style(color=theme.border)), Segment(" ")]
    cells = cell_len(line) + (0 if plain else 2)
    padding_style = Style(color=theme.text_emphasis) if plain else Style.null()
    if cells < width:
        segments.append(Segment(" " * (width - cells), padding_style))
    elif cells > width:
        segments = list(Segment.adjust_line_length(segments, width, padding_style))
    if right_gutter:
        segments.append(Segment(" " * right_gutter, Style.null()))
    return PreparedLine(tuple(segments), width + right_gutter)


def _prepare_reasoning_layout(source: str, *, width: int, theme: TuiTheme) -> ReasoningLayout:
    wrapped = wrap_plain_lines(source, max(1, width - 2))
    return ReasoningLayout(
        width,
        theme,
        tuple(
            _render_stream_line(line, width=width, theme=theme, plain=False, right_gutter=1)
            for line in wrapped
        ),
    )


def _prepare_stream_text(
    source: str, *, width: int, theme: TuiTheme, plain: bool
) -> tuple[list[PreparedLine], str, list[PreparedLine]]:
    wrapped = wrap_plain_lines(source, max(1, width if plain else width - 2))
    stable = [
        _render_stream_line(line, width=width, theme=theme, plain=plain) for line in wrapped[:-1]
    ]
    trailing = wrapped[-1] if wrapped else ""
    tail = (
        [_render_stream_line(trailing, width=width, theme=theme, plain=plain)] if trailing else []
    )
    return stable, trailing, tail


class ReasoningLines(RangeSelectionOnly, Widget):
    """Append-only row geometry for one streaming plain-text block.

    Completed visual lines render exactly once through the shared plain-text
    preparation. Only the final, not-yet-full visual line re-renders while it
    grows, so even a source line without newlines has bounded per-flush cost.
    """

    can_focus = False
    _plain_text = False

    def __init__(self, *, classes: str = "reasoning-lines") -> None:
        super().__init__(classes=classes)
        self._source_parts: list[str] = []
        self._pending_parts: list[str] = []
        self._lines: list[PreparedLine] = []
        self._pending_lines: list[PreparedLine] = []
        self._render_width = 0
        self._deferred_render = False
        self._source_revision = 0
        self._render_active = False
        self._render_idle = asyncio.Event()
        self._render_idle.set()

    @property
    def text(self) -> str:
        """The exact stream source, independent from visual wrapping."""
        return "".join(self._source_parts)

    @property
    def rendered_text(self) -> str:
        return "\n".join(line.text.rstrip() for line in (*self._lines, *self._pending_lines))

    def append(self, fragment: str) -> None:
        if not fragment:
            return
        self._source_parts.append(fragment)
        self._pending_parts.append(fragment)
        self._render_updates()

    def replace(self, text: str) -> None:
        """Replace the source after an infrequent structural boundary."""
        if not text and not self._source_parts:
            return
        self._source_revision += 1
        self._deferred_render = False
        self._render_width = 0
        self._source_parts = [text] if text else []
        self._pending_parts = [text] if text else []
        self._lines.clear()
        self._pending_lines.clear()
        self._render_updates()
        if not text:
            self.refresh(layout=True)

    def refresh_theme(self) -> None:
        self._source_revision += 1
        self._render_width = 0
        self._render_updates()

    def on_resize(self, event: Resize) -> None:
        if self._deferred_render or self.content_region.width != self._render_width:
            self._render_updates()

    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        if not width:
            return 0
        return len(self._lines) + len(self._pending_lines)

    def render_line(self, y: int) -> Strip:
        committed = len(self._lines)
        if y < committed:
            line = self._lines[y]
        elif y - committed < len(self._pending_lines):
            line = self._pending_lines[y - committed]
        else:
            return Strip.blank(
                self.size.width or 1,
                Style(color=theme_for(self).text_primary),
            )
        # Prepared rows carry neither selection styling nor Textual's
        # source-offset metadata, so both are attached per line here.
        painted = materialize_line(line).apply_style(
            Style(
                color=theme_for(self).text_emphasis
                if self._plain_text
                else theme_for(self).text_primary
            )
        )
        selection = self.text_selection
        if selection is not None and (span := selection.get_span(y)) is not None:
            painted = _apply_selection_style(
                painted,
                *span,
                self.screen.get_component_rich_style("screen--selection", partial=True),
            )
        return painted.apply_offsets(0, y)

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        return selection.extract(self.rendered_text), "\n"

    def _render_updates(self) -> None:
        """Prepare buffered source at the current content width.

        A width change rebuilds every row (rare); otherwise only newly
        completed visual lines and the trailing partial visual line render, so
        per-flush work stays proportional to the new text.
        """
        width = self.content_region.width
        if width <= 0:
            if not self._deferred_render and self._source_parts:
                self._deferred_render = True
                self.call_after_refresh(self._render_deferred_updates)
            return
        self._deferred_render = False
        if self._render_active:
            return
        rebuild = width != self._render_width
        source = self.text if rebuild else "".join(self._pending_parts)
        if not source:
            return

        if len(source) >= _BACKGROUND_MARKDOWN_CHARS:
            self._render_active = True
            self._render_idle.clear()
            self.run_worker(self._render_pending(), group="stream-lines")
        else:
            self._commit_lines(
                _prepare_stream_text(
                    source,
                    width=width,
                    theme=theme_for(self),
                    plain=self._plain_text,
                ),
                consumed=len(self._pending_parts),
                rebuild=rebuild,
                width=width,
            )

    def _commit_lines(
        self,
        prepared: tuple[list[PreparedLine], str, list[PreparedLine]],
        *,
        consumed: int,
        rebuild: bool,
        width: int,
    ) -> None:
        start = 0 if rebuild else len(self._lines)
        previous_height = len(self._lines) + len(self._pending_lines)
        stable, trailing, tail = prepared
        if rebuild:
            self._lines.clear()
        self._lines.extend(stable)
        self._render_width = width
        self._pending_parts[:consumed] = [trailing] if trailing else []
        self._pending_lines = tail
        height = len(self._lines) + len(tail)
        if rebuild:
            self.refresh(layout=True)
        else:
            self.refresh(
                Region(0, start, width, max(previous_height, height) - start),
                layout=height != previous_height,
            )

    async def _render_pending(self) -> None:
        try:
            while self.is_mounted and self._source_parts:
                width = self.content_region.width
                if width <= 0:
                    return
                rebuild = width != self._render_width
                revision, theme = self._source_revision, theme_for(self)
                consumed = len(self._pending_parts)
                prepared = await asyncio.to_thread(
                    _prepare_stream_text,
                    self.text if rebuild else "".join(self._pending_parts),
                    width=width,
                    theme=theme,
                    plain=self._plain_text,
                )
                if (
                    revision != self._source_revision
                    or width != self.content_region.width
                    or theme != theme_for(self)
                ):
                    continue
                more = len(self._pending_parts) > consumed
                self._commit_lines(prepared, consumed=consumed, rebuild=rebuild, width=width)
                if not more:
                    return
        finally:
            self._render_active = False
            self._render_idle.set()

    async def wait_until_rendered(self) -> None:
        if self._deferred_render and self.is_mounted:
            await self.wait_for_refresh()
        await self._render_idle.wait()

    async def completed_layout(self) -> ReasoningLayout | None:
        """Transfer completed geometry; an unlaid-out body has nothing to reuse."""
        if self._deferred_render:
            return None
        await self.wait_until_rendered()
        width = self.content_region.width
        if self._deferred_render or width <= 0 or self._render_width != width:
            return None
        lines = (*self._lines, *self._pending_lines)
        if self.text.endswith("\n"):
            lines += (_render_stream_line("", width=width, theme=theme_for(self), plain=False),)
        return ReasoningLayout(width, theme_for(self), lines)

    def _render_deferred_updates(self) -> None:
        if self._deferred_render and self.content_region.width > 0:
            self._render_updates()


class AssistantTailLines(ReasoningLines):
    """Append-only plain-text presentation for the mutable Markdown tail.

    Markdown syntax remains visible while its structure can still change.
    Once a following block establishes the boundary, immutable history renders
    the completed source exactly once through ``assistant_markdown``.
    """

    def __init__(self) -> None:
        super().__init__(classes="assistant-markdown")

    _plain_text = True


def _summary_line(
    title: str,
    *,
    marker_tone: str,
    details: Iterable[tuple[str, str]],
    theme: TuiTheme,
) -> Text:
    summary = Text()
    summary.append(f"{theme.brand_mark} ", style=marker_tone)
    summary.append(title, style=theme.text_primary)
    for value, tone in details:
        summary.append(theme.section_separator, style=theme.text_lowlight)
        summary.append(value, style=tone)
    return summary


def _compaction_summary(compaction: CompactionPresentation, theme: TuiTheme) -> Text:
    noun = "message" if compaction.covered_message_count == 1 else "messages"
    details = [
        (
            f"{compaction.covered_message_count} {noun}",
            theme.text_lowlight,
        )
    ]
    if compaction.tokens_reduced is not None:
        details.append(
            (
                f"{format_compact_count(compaction.tokens_reduced)} tokens",
                theme.text_lowlight,
            )
        )
    if compaction.duration_seconds is not None:
        details.append(
            (
                format_duration(compaction.duration_seconds),
                theme.text_lowlight,
            )
        )
    return _summary_line(
        "Context compacted",
        marker_tone=theme.accent,
        details=details,
        theme=theme,
    )


def _run_summary(run: RunPresentation, theme: TuiTheme) -> Text:
    marker_tone = (
        theme.failure
        if run.status == "failed"
        else theme.accent
        if run.status == "completed"
        else theme.text_primary
    )
    details: list[tuple[str, str]] = []
    if run.duration_seconds is not None:
        details.append((format_duration(run.duration_seconds), theme.text_lowlight))
    if run.status not in {"completed", "failed"}:
        details.append((run.status, theme.text_lowlight))
    if run.status == "failed" and run.error:
        details.append((" ".join(run.error.split()), theme.failure))
    return _summary_line(
        run.model,
        marker_tone=marker_tone,
        details=details,
        theme=theme,
    )


def _reasoning_rows(
    request: _EntryRenderRequest,
    layout: ReasoningLayout | None,
    console: Console,
    options: ConsoleOptions,
) -> list[PreparedLine]:
    """Compose the label and already wrapped body without re-rendering every line."""
    label = _thought_label(
        request.entry.reasoning_seconds,
        expanded=request.reasoning_expanded,
        theme=request.theme,
    )
    rows = _render_rows(console, options, Padding(label, (0, 0, 1, 0)))
    if request.reasoning_expanded and layout is not None:
        rows.extend(
            row
            if row.cell_length == options.max_width
            else PreparedLine((*row.segments, Segment(" ", Style.null())), options.max_width)
            for row in layout.lines
        )
        rows.append(PreparedLine.blank(options.max_width, Style.null()))
    return rows


def _entry_renderables(
    request: _EntryRenderRequest,
    render_tool: ToolActivityRenderer,
) -> list[tuple[RenderableType, _PieceTag]]:
    """Build Rich renderables from a detached presentation snapshot."""

    entry = request.entry
    theme = request.theme
    if entry.kind in _FRAMED_MESSAGE_KINDS:
        return [
            (
                Padding(
                    _MessageContent(
                        entry.text,
                        theme,
                        created_at=entry.created_at,
                        lowlight=entry.kind in {"harness", "command"},
                        reference_start=entry.reference_start,
                        source_label=entry.message_source.label if entry.message_source else None,
                        text_spans=entry.text_spans,
                        truncate_lines=entry.truncate_lines,
                    ),
                    (1, 0),
                ),
                "user" if entry.kind == "user" else "body",
            )
        ]
    if entry.kind == "tool":
        assert entry.tool is not None
        rendered = render_tool(
            entry.tool,
            frame=0,
            theme=theme,
            agent=entry.agent,
        )
        if entry.tool.name == "SpawnAgent" and entry.run_id is not None:
            if request.highlighted:
                rendered = theme.highlight_text(rendered)
            rendered.stylize(_ACTION_STYLE, 0, len(rendered))
        return [(rendered, "body")]
    if entry.kind == "notice":
        summary = _summary_line(entry.text, marker_tone=theme.accent, details=(), theme=theme)
        return [(Padding(summary, (0, 0, 1, 0)), "body")]
    if entry.kind == "compaction":
        assert entry.compaction is not None
        summary = _compaction_summary(entry.compaction, theme)
        return [(Padding(summary, (0, 0, 1, 0)), "body")]
    if entry.kind == "run":
        assert entry.run is not None
        summary = _run_summary(entry.run, theme)
        if request.trace_collapsed is not None:
            if request.highlighted:
                marker = (
                    theme.collapsed_disclosure_marker
                    if request.trace_collapsed
                    else theme.expanded_disclosure_marker
                )
                summary = Text(marker) + summary[1:]
                summary.append(theme.section_separator, style=theme.text_lowlight)
                summary.append(f"{'show' if request.trace_collapsed else 'hide'} trace")
                summary = theme.highlight_text(summary)
            summary.stylize(_ACTION_STYLE)
            summary.no_wrap = True
            summary.overflow = "ellipsis"
        return [(Padding(summary, (0, 0, 1, 0)), "body")]

    pieces: list[tuple[RenderableType, _PieceTag]] = []
    if entry.text:
        pieces.append(
            (
                Padding(assistant_markdown(entry.text, theme), (0, 0, 1, 0)),
                "body",
            )
        )
    return pieces


def _render_rows(
    console: Console,
    options: ConsoleOptions,
    renderable: RenderableType,
) -> list[PreparedLine]:
    """Render one immutable piece using captured console geometry."""

    width = options.max_width
    rows = [PreparedLine(tuple(line), width) for line in console.render_lines(renderable, options)]
    return rows or [PreparedLine.blank(width)]


def _render_entry_requests(
    requests: tuple[_EntryRenderRequest, ...],
    *,
    render_tool: ToolActivityRenderer,
    console: Console,
    options: ConsoleOptions,
    render_contexts: dict[TuiTheme, tuple[Console, ConsoleOptions]],
) -> tuple[_RenderedEntry, ...]:
    """Parse Markdown, highlight code, and render a detached entry batch."""

    def context_for(theme: TuiTheme) -> tuple[Console, ConsoleOptions]:
        try:
            return render_contexts[theme]
        except KeyError:
            render_console = Console(
                color_system=console.color_system,  # type: ignore[arg-type]
                force_terminal=console.is_terminal,
                theme=theme.rich_theme(),
                width=options.max_width,
                no_color=console.no_color,
                tab_size=console.tab_size,
                legacy_windows=console.legacy_windows,
                safe_box=console.safe_box,
            )
            context = (
                render_console,
                render_console.options.update_width(options.max_width),
            )
            render_contexts[theme] = context
            return context

    rendered: list[_RenderedEntry] = []
    for request in requests:
        layout = request.reasoning_layout
        if layout is not None and (
            layout.width != max(1, options.max_width - 1) or layout.theme != request.theme
        ):
            layout = None
        if request.entry.reasoning and request.reasoning_expanded and layout is None:
            layout = _prepare_reasoning_layout(
                request.entry.reasoning, width=max(1, options.max_width - 1), theme=request.theme
            )
        pieces: list[tuple[list[PreparedLine], _PieceTag]] = (
            [(_reasoning_rows(request, layout, *context_for(request.theme)), "reasoning")]
            if request.entry.kind == "assistant" and request.entry.reasoning
            else []
        )
        pieces.extend(
            (_render_rows(*context_for(request.theme), renderable), tag)
            for renderable, tag in _entry_renderables(request, render_tool)
        )
        rendered.append(
            _RenderedEntry(
                entry_index=request.entry_index,
                pieces=tuple(pieces),
                reasoning_layout=layout,
                reasoning_expanded=request.reasoning_expanded,
                trace_collapsed=request.trace_collapsed,
            )
        )
    return tuple(rendered)
