import re
import unicodedata
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Literal, Required, TypedDict, TypeVar, cast

from rich.table import Table
from rich.text import Text
from textual.css.styles import RulesMap
from textual.screen import Screen
from textual.timer import Timer
from textual.visual import RichVisual, VisualType
from textual.widget import Widget
from textual.widgets.option_list import Option

from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TuiTheme, label_text, theme_for


def toggle_label(enabled: bool) -> str:
    return "On" if enabled else "Off"


@dataclass(frozen=True, slots=True)
class Choice:
    value: str
    label: str
    description: str = ""
    accent: str | None = None
    trailing: str = ""
    group: str = ""
    group_trailing: str = ""
    disabled: bool = False
    marker: str = ""
    selection_marker: str = ""
    edit_value: str | None = field(default=None, repr=False)
    edit_placeholder: str = ""
    loading: bool = False
    description_accent: str | None = None
    destructive: bool = False
    edit_lines: int = 1
    masked: bool = False
    leading_swatch: str | None = None
    swatches: tuple[str, ...] = ()
    swatch_marker_index: int | None = None
    trailing_accent: str | None = None
    trailing_swatch: str | None = None
    trailing_badge: str = ""
    enabled_state: bool | None = None
    wrap: bool = False
    search_alias: str = ""

    @classmethod
    def toggle(
        cls,
        value: str,
        label: str,
        enabled: bool,
        *,
        group: str = "",
        search_alias: str = "",
    ) -> Choice:
        return cls(
            value,
            label,
            group=group,
            trailing=toggle_label(enabled),
            enabled_state=enabled,
            search_alias=search_alias,
        )

    @property
    def row_description(self) -> str:
        """Keep warnings visible even when the row has a right-hand value."""
        if (self.trailing or self.trailing_badge) and not self.description_accent:
            return ""
        return self.description


ChoiceSelectionHandler = Callable[[str], Awaitable[tuple[Choice, ...] | None]]


ChoiceRefreshHandler = Callable[[], Awaitable[tuple[Choice, ...] | None]]


ChoiceTabHandler = Callable[[], Awaitable[None]]


ChoiceCancelHandler = Callable[[], bool]


ChoiceAdjustmentHandler = Callable[[str, int], tuple[Choice, ...] | None]


MultiChoiceConfirmationHandler = Callable[[tuple[str, ...]], Awaitable[tuple[Choice, ...] | None]]


ChoiceEditHandler = Callable[[str, str], Awaitable[tuple[Choice, ...] | None]]


ScreenResult = TypeVar("ScreenResult")


MenuDestination = Literal["actions", "plugins", "sessions", "tasks", "skills", "help"]


class ChoicePageOptions(TypedDict, total=False):
    title: Required[str]
    placeholder: Required[str | None]
    choices: Required[tuple[Choice, ...]]
    description: str
    initial_value: str | None
    on_highlight: Callable[[str], None] | None
    on_select: ChoiceSelectionHandler | None
    on_refresh: ChoiceRefreshHandler | None
    on_cancel: ChoiceCancelHandler | None
    on_adjust: ChoiceAdjustmentHandler | None
    on_tab: ChoiceTabHandler | None
    retain_focus_position_on_select: bool
    retain_for_switching: bool
    interaction_hint: str | None


class _SavedPage(ChoicePageOptions):
    navigation_id: MenuDestination | None
    filter_value: str


def display_sort_key(value: str | None, *, fallback: str) -> tuple[str, str]:
    normalized_fallback = unicodedata.normalize("NFKC", fallback).casefold()
    normalized_value = unicodedata.normalize("NFKC", (value or "").strip()).casefold()
    return (normalized_value or normalized_fallback, normalized_fallback)


def model_name_sort_key(
    display_name: str | None, *, model_id: str
) -> tuple[tuple[tuple[int, int | str], ...], str]:
    display_name = unicodedata.normalize("NFKC", (display_name or "").strip())
    name = display_name if display_name and display_name.isascii() else model_id
    normalized = unicodedata.normalize("NFKC", name).casefold()
    parts = tuple(
        (1, int(part)) if part.isdecimal() else (0, part)
        for part in re.findall(r"\d+|\D+", normalized)
    )
    return parts, unicodedata.normalize("NFKC", model_id).casefold()


class _ChoiceRowTable(Table):
    """A single table row whose cells truncate horizontally instead of wrapping."""

    content_height = 1


@dataclass(slots=True)
class _MenuRow:
    """Measure fixed-height entries without building Rich tables outside the viewport."""

    choice: Choice
    theme: TuiTheme
    accent: str
    frame: int
    _body: Table | Text | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def content_height(self) -> int:
        choice = self.choice
        lines = choice.label.count("\n") + 1
        if choice.swatches:
            return lines
        if description := choice.row_description:
            lines += description.count("\n") + 1
        return max(lines, choice.trailing.count("\n") + 1)

    @property
    def body(self) -> Table | Text:
        if self._body is None:
            self._body = _choice_prompt(
                self.choice, group_accent=self.accent, spinner_frame=self.frame, theme=self.theme
            )
        return self._body

    def __rich__(self) -> Table | Text:
        return self.body


class _RowOption(Option):
    @property
    def prompt(self) -> VisualType:
        return self._prompt.body if isinstance(self._prompt, _MenuRow) else self._prompt


class _ChoiceRowVisual(RichVisual):
    def __init__(self, widget: Widget, table: _ChoiceRowTable | _MenuRow) -> None:
        super().__init__(widget, table)
        self._height = table.content_height

    def get_height(self, rules: RulesMap, width: int) -> int:
        return self._height


class _ChoiceGroupHeader(_ChoiceRowTable):
    """Marks a table-backed group heading without conflating it with disabled rows."""


class _ChoiceGroupHeaderText(Text):
    """Marks a text-backed group heading without conflating it with disabled rows."""


def _choice_prompt(
    choice: Choice,
    *,
    group_accent: str,
    spinner_frame: int = 0,
    theme: TuiTheme = DEFAULT_TUI_THEME,
) -> Table | Text:
    """Render one selectable row independently from its surrounding group chrome."""

    if choice.swatches:
        palette = Text(no_wrap=True)
        leading_mark = (
            theme.spinner_frames[spinner_frame] if choice.loading else theme.session_node_mark
        )
        palette.append(leading_mark, style=choice.leading_swatch or choice.accent or "")
        palette.append("  ")
        for index, color in enumerate(choice.swatches):
            mark = (
                theme.selected_session_node_mark
                if index == choice.swatch_marker_index
                else theme.session_node_mark
            )
            palette.append(mark, style=color)
        row = cast(_ChoiceRowTable, _ChoiceRowTable.grid(expand=True, padding=0))
        row.content_height = choice.label.count("\n") + 1
        row.add_column(width=len(choice.swatches) + 3, no_wrap=True)
        row.add_column(width=2)
        row.add_column(justify="right", overflow="ellipsis", no_wrap=True)
        row.add_row(
            palette,
            "",
            label_text(
                choice.label, theme=theme, style=choice.trailing_accent or choice.accent or ""
            ),
        )
        return row

    state_style = theme.text_lowlight if choice.enabled_state is False else ""
    label = Text(overflow="fold" if choice.wrap else "ellipsis", no_wrap=not choice.wrap)
    marker = theme.spinner_frames[spinner_frame] if choice.loading else choice.marker
    markers = tuple(value for value in (choice.selection_marker, marker) if value)
    if markers:
        label.append(f"{' '.join(markers)} ", style=f"bold {group_accent}")
    label.append(label_text(choice.label, theme=theme, style=state_style or choice.accent or ""))
    if description := choice.row_description:
        label.append(
            label_text(
                f"\n{description}",
                theme=theme,
                style=(
                    theme.danger
                    if choice.destructive
                    else choice.description_accent or theme.text_lowlight
                ),
            )
        )
    if choice.trailing or choice.trailing_badge:
        row = cast(_ChoiceRowTable, _ChoiceRowTable.grid(expand=True, padding=0))
        row.add_column(overflow="ellipsis")
        row.add_column(ratio=1, min_width=1)
        row.add_column(width=2)
        row.add_column(justify="right", overflow="ellipsis")
        trailing = Text(overflow="ellipsis", no_wrap=True)
        if choice.trailing_badge:
            trailing.append(
                choice.trailing_badge, style=choice.trailing_accent or theme.text_lowlight
            )
            if choice.trailing:
                trailing.append(theme.inline_separator, style=theme.text_lowlight)
        trailing.append(
            label_text(
                choice.trailing, theme=theme, style=choice.trailing_accent or theme.text_lowlight
            )
        )
        if choice.trailing_swatch is not None:
            trailing.append(theme.inline_separator, style=theme.text_lowlight)
            trailing.append(theme.session_node_mark, style=choice.trailing_swatch)
        row.add_row(label, "", "", trailing)
        row.content_height = max(label.plain.count("\n"), trailing.plain.count("\n")) + 1
        return row
    return label


def group_header(choice: Choice, accent: str, theme: TuiTheme) -> Text | Table:
    if not choice.group_trailing:
        return _ChoiceGroupHeaderText(
            choice.group, style=f"bold {accent}", overflow="ellipsis", no_wrap=True
        )
    row = cast(_ChoiceGroupHeader, _ChoiceGroupHeader.grid(expand=True, padding=0))
    row.add_column(ratio=1, overflow="ellipsis", no_wrap=True)
    row.add_column(justify="right", no_wrap=True)
    row.add_row(
        label_text(choice.group, theme=theme, style=f"bold {accent}"),
        label_text(choice.group_trailing, theme=theme, style=theme.text_lowlight),
    )
    row.content_height = max(choice.group.count("\n"), choice.group_trailing.count("\n")) + 1
    return row


def grouped_choice_options(
    choices: tuple[Choice, ...],
    *,
    group_accent: str | None = None,
    spinner_frame: int = 0,
    theme: TuiTheme = DEFAULT_TUI_THEME,
) -> list[Option]:
    """Render choices with the shared TUI group headers and row treatment."""

    options: list[Option] = []
    resolved_group_accent = theme.text_emphasis if group_accent is None else group_accent
    previous_group = ""
    for choice in choices:
        if choice.group != previous_group:
            if choice.group:
                if options:
                    options.append(Option(Text(" "), disabled=True))
                options.append(
                    Option(group_header(choice, resolved_group_accent, theme), disabled=True)
                )
            previous_group = choice.group
        entry = _MenuRow(choice, theme, resolved_group_accent, spinner_frame)
        options.append(
            _RowOption(
                entry.body if choice.wrap else entry, id=choice.value, disabled=choice.disabled
            )
        )
    return options


class MenuLoading:
    """Animate explicit requests on their owning page until completion or dismissal."""

    def __init__(self, screen: Screen, refresh: Callable[[set[str | None]], None]) -> None:
        self.screen = screen
        self.refresh = refresh
        self.requests: dict[object, tuple[int, str | None]] = {}
        self.revision = 0
        self.values: set[str | None] = set()
        self.rows: set[str | None] = set()
        self.frame = 0
        self.timer: Timer | None = None

    def stop(self) -> None:
        if self.timer is not None:
            self.timer.stop()
            self.timer = None
        self.frame = 0

    def sync(self, theme: TuiTheme) -> None:
        if not (self.values or self.rows) or len(theme.spinner_frames) == 1:
            self.stop()
        elif self.timer is None:
            self.timer = self.screen.set_interval(theme.spinner_interval_seconds, self.tick)

    def tick(self) -> None:
        self.frame = (self.frame + 1) % len(theme_for(self.screen).spinner_frames)
        self.refresh(self.values | self.rows)

    @contextmanager
    def track(self, value: str | None = None) -> Generator[None]:
        request = object()
        self.requests[request] = self.revision, value
        self.screen.call_later(self.update)
        try:
            yield
        finally:
            del self.requests[request]
            self.update()

    def update(self) -> None:
        active = {v for rev, v in self.requests.values() if rev == self.revision}
        if active != self.values and self.screen.is_attached:
            changed = active ^ self.values
            self.values = active
            self.sync(theme_for(self.screen))
            self.refresh(changed)


@dataclass(frozen=True, slots=True)
class CredentialEdit:
    source: Literal["inline", "env"]
    value: str = field(repr=False)


def credential_trailing(edit: CredentialEdit, *, configured: bool, theme: TuiTheme) -> str:
    if not configured:
        return ""
    mask = theme.mask_character * 5
    return f"{mask} [{'KEY' if edit.source == 'inline' else 'ENV'}]"
