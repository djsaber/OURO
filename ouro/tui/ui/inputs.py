"""Terminal cursor synchronization and cell-aware inline editing."""

from dataclasses import dataclass
from typing import cast

from rich.cells import get_character_cell_size
from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.document._document_navigator import DocumentNavigator
from textual.screen import Screen
from textual.widgets import Input, TextArea

from ouro.tui.terminal.rendering import RenderLineCache
from ouro.tui.terminal.theme import TuiTheme
from ouro.tui.terminal.wrapping import ProseDocument


def _is_alt_modified_text(event: events.Key) -> bool:
    """Return whether a printable key is modified by Alt."""

    return event.is_printable and "alt" in event.key.split("+")


class _TerminalCursorSync:
    """Keep the terminal cursor aligned with a focused input after layout."""

    def on_mount(self) -> None:
        text_input = cast(Input | TextArea, self)
        text_input.screen.screen_layout_refresh_signal.subscribe(
            text_input, self._sync_terminal_cursor_after_layout, immediate=True
        )

    def on_unmount(self) -> None:
        text_input = cast(Input | TextArea, self)
        text_input.screen.screen_layout_refresh_signal.unsubscribe(text_input)

    def _sync_terminal_cursor_after_layout(self, screen: Screen) -> None:
        text_input = cast(Input | TextArea, self)
        if not text_input.has_focus or not screen.is_active or not text_input.is_on_screen:
            return
        cursor_position = text_input.cursor_screen_offset
        if text_input.app.cursor_position == cursor_position:
            return
        text_input.app.cursor_position = cursor_position
        text_input.refresh()


class TuiInput(_TerminalCursorSync, Input):
    """Single-line input that reserves Alt-modified keys for TUI commands."""

    BINDINGS = [
        Binding("ctrl+a", "select_all", "Select all", show=False),
        Binding("ctrl+home", "home", "Start", show=False),
        Binding("ctrl+end", "end", "End", show=False),
        Binding("ctrl+backspace", "delete_left_word", "Delete word left", show=False),
    ]

    async def _on_key(self, event: events.Key) -> None:
        if _is_alt_modified_text(event):
            event.stop()
            event.prevent_default()
            return
        await super()._on_key(event)


class TuiTextArea(_TerminalCursorSync, TextArea, inherit_bindings=False):
    """Multi-line input that reserves Alt-modified keys for TUI commands."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._line_cache = RenderLineCache(self._line_cache.maxsize)

    def on_unmount(self) -> None:
        self._line_cache.clear()

    BINDINGS = [
        *(
            binding
            for binding in TextArea.BINDINGS
            if getattr(binding, "key", "") not in {"home,ctrl+a", "f6", "f7"}
        ),
        Binding("home", "cursor_line_start", "Line start", show=False),
        Binding("ctrl+a", "select_all", "Select all", show=False),
        Binding("ctrl+home", "document_start", "Document start", show=False),
        Binding("ctrl+end", "document_end", "Document end", show=False),
        # Some terminals encode Ctrl+Enter as LF, which Textual names Ctrl+J.
        Binding("ctrl+enter,ctrl+j", "newline", "New line", show=False),
    ]

    def action_document_start(self) -> None:
        self.move_cursor((0, 0))

    def action_document_end(self) -> None:
        self.move_cursor(self.document.end)

    def action_newline(self) -> None:
        if not self.read_only:
            self._replace_via_keyboard("\n", *self.selection)

    def _rewrap_and_refresh_virtual_size(self) -> None:
        if not isinstance(self.wrapped_document, ProseDocument):
            self.wrapped_document = ProseDocument(self.document, tab_width=self.indent_width)
            self.navigator = DocumentNavigator(self.wrapped_document)
        super()._rewrap_and_refresh_virtual_size()

    def watch_selection(self) -> None:
        """Finish cursor scrolling after an edit has updated the document geometry."""

        if self.is_mounted and self.cursor_screen_offset not in self.scrollable_content_region:
            self.call_next(self._restore_cursor_visibility)

    def _restore_cursor_visibility(self) -> None:
        if self.is_mounted:
            self.scroll_cursor_visible()

    async def _on_key(self, event: events.Key) -> None:
        if _is_alt_modified_text(event):
            event.stop()
            event.prevent_default()
            return
        await super()._on_key(event)


def edit_row_ranges(value: str, width: int) -> tuple[tuple[int, int], ...]:
    """Wrap editor rows by terminal cells while retaining source cursor offsets.

    A newline and the end of the document each reserve a cursor cell. Their
    offsets remain addressable even when the preceding row fills the viewport.
    """

    rows = []
    start = cells = 0
    display = value + " "
    for index, character in enumerate(display):
        size = get_character_cell_size(" " if character in "\n\t" else character)
        if cells + size > width and index > start:
            rows.append((start, index))
            start, cells = index, 0
        cells += size
        if character == "\n":
            rows.append((start, index + 1))
            start, cells = index + 1, 0
    if start < len(display):
        rows.append((start, len(display)))
    return tuple(rows)


def multiline_edit_prompt(
    value: str, *, cursor: int, width: int, height: int, first_row: int, cursor_style: str
) -> tuple[Text, int]:
    """Render a fixed-height window that follows the inline edit cursor."""

    rows = edit_row_ranges(value, width)
    cursor_row = next(index for index, (start, end) in enumerate(rows) if start <= cursor < end)
    first_row = max(0, min(first_row, cursor_row, len(rows) - height))
    if cursor_row >= first_row + height:
        first_row = cursor_row - height + 1
    display = (value + " ").replace("\n", " ").replace("\t", " ")
    lines = []
    for start, end in rows[first_row : first_row + height]:
        line = Text(display[start:end], style="not bold", no_wrap=True)
        if start <= cursor < end:
            line.stylize(cursor_style, cursor - start, cursor - start + 1)
        lines.append(line)
    lines.extend(Text(" ") for _ in range(height - len(lines)))
    return Text("\n", no_wrap=True).join(lines), first_row


@dataclass(slots=True)
class InlineEditor:
    text: str
    lines: int
    cursor: int = 0
    first: int = 0
    blink: bool = True

    def __post_init__(self) -> None:
        self.cursor = len(self.text)

    def replace(self, start: int, end: int, value: str = "") -> None:
        self.text = self.text[:start] + value + self.text[end:]
        self.cursor = start + len(value)

    def move_line(self, direction: int, width: int) -> None:
        rows = edit_row_ranges(self.text, width)
        current = next(
            index for index, (start, end) in enumerate(rows) if start <= self.cursor < end
        )
        target = max(0, min(current + direction, len(rows) - 1))
        start, end = rows[target]
        self.cursor = min(start + self.cursor - rows[current][0], end - 1)

    def prompt(
        self, theme: TuiTheme, width: int, placeholder: str, trailing: str, masked: bool
    ) -> Text:
        display_text = theme.mask_character * len(self.text) if masked else self.text
        cursor_style = f"not bold reverse {theme.accent}" if self.blink else "not bold"
        if self.lines > 1:
            prompt, self.first = multiline_edit_prompt(
                display_text,
                cursor=self.cursor,
                width=width,
                height=self.lines,
                first_row=self.first,
                cursor_style=cursor_style,
            )
            return prompt
        prompt = Text(no_wrap=True)
        if not display_text:
            prompt.append(" ", style=cursor_style)
            if placeholder:
                prompt.append(
                    " ".join(placeholder.splitlines()),
                    style=f"not bold {theme.text_lowlight} italic",
                )
            prompt.truncate(width, overflow="ellipsis")
        else:
            start, end = self.bounds(display_text, width)
            if start:
                prompt.append("…", style=f"not bold {theme.text_lowlight}")
            prompt.append(display_text[start : self.cursor], style="not bold")
            prompt.append(display_text[self.cursor : self.cursor + 1] or " ", style=cursor_style)
            prompt.append(display_text[self.cursor + 1 : end], style="not bold")
            if end < len(display_text):
                prompt.append("…", style=f"not bold {theme.text_lowlight}")
        if trailing:
            prompt.pad_right(max(0, width - prompt.cell_len) + 2)
            prompt.append(trailing, style=f"not bold {theme.text_lowlight}")
        return prompt

    def bounds(self, display_text: str, width: int) -> tuple[int, int]:
        """Return a stable single-line window that always contains the edit cursor."""

        cursor = min(self.cursor, len(display_text))
        start = min(self.first, cursor)
        end = cursor + 1 if cursor < len(display_text) else len(display_text)
        cell_offsets = [0]
        for character in display_text:
            cell_offsets.append(cell_offsets[-1] + get_character_cell_size(character))

        def view_width(candidate_start: int, candidate_end: int) -> int:
            return (
                (1 if candidate_start else 0)
                + cell_offsets[candidate_end]
                - cell_offsets[candidate_start]
                + (1 if candidate_end < len(display_text) else 0)
                + (1 if cursor == len(display_text) else 0)
            )

        while start < cursor and view_width(start, end) > width:
            start += 1
        while end < len(display_text) and view_width(start, end + 1) <= width:
            end += 1
        while start > 0 and view_width(start - 1, end) <= width:
            start -= 1

        self.first = start
        return start, end

    def edit(self, command: str) -> None:
        match command:
            case "home":
                self.cursor = self.text.rfind("\n", 0, self.cursor) + 1
            case "end":
                end = self.text.find("\n", self.cursor)
                self.cursor = end if end >= 0 else len(self.text)
            case "clear":
                self.replace(0, len(self.text))
            case "backspace":
                self.replace(max(0, self.cursor - 1), self.cursor)
            case "delete":
                self.replace(self.cursor, self.cursor + 1)
            case "newline":
                self.replace(self.cursor, self.cursor, "\n")


class SelectionFilter(TuiInput):
    BINDINGS = [Binding("space", "screen.toggle_choice", "Toggle", show=False, priority=True)]
