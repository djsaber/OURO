from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from math import ceil

from rich.cells import cell_len
from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.message import Message
from textual.timer import Timer
from textual.widgets import Static

from ouro.tui.terminal.presentation import (
    ACTIVITY_LABELS,
    BUSY_ACTIVITIES,
    approval_status_label,
    format_compact_count,
)
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TuiTheme, label_text, theme_for
from ouro.tui.ui.menu_parts import Choice


class ActivityIndicator(Static):
    """Animated activity and model status shown beside the composer."""

    class ApprovalRequested(Message):
        """Posted when the user clicks the approval status segment."""

    def __init__(self) -> None:
        super().__init__(id="activity-indicator")
        self._frame = 0
        self._activity = "idle"
        self._pending_operations = 0
        self._show_pending = False
        self._approval_mode: str = "ask"
        self._unattended: bool = False
        self._approval_interactive: bool = True
        self._approval_span: tuple[int, int] | None = None
        self._approval_hover: bool = False
        self._model = "starting"
        self._model_attempt: int | None = None
        self._model_max_attempts: int | None = None
        self._reasoning: str | None = None
        self._reasoning_peak = False
        self._subagent: str | None = None
        self._session_control_labels: tuple[str, ...] = ()
        self._timer: Timer | None = None

    def on_mount(self) -> None:
        self.refresh_theme()

    def on_unmount(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def set_activity(
        self,
        activity: str,
        *,
        model_attempt: int | None = None,
        model_max_attempts: int | None = None,
    ) -> None:
        if (
            activity == self._activity
            and model_attempt == self._model_attempt
            and model_max_attempts == self._model_max_attempts
        ):
            return
        self._activity = activity
        self._model_attempt = model_attempt
        self._model_max_attempts = model_max_attempts
        self._sync_spinner_timer()
        if activity not in BUSY_ACTIVITIES:
            self._frame = 0
        self._render_indicator()

    def set_model(self, model: str) -> None:
        if model == self._model:
            return
        self._model = model
        self._render_indicator()

    @contextmanager
    def pending_operation(self) -> Generator[None]:
        """Show menu work without replacing the session's runtime activity."""

        self._pending_operations += 1
        self.call_later(self._refresh_pending)
        try:
            yield
        finally:
            self._pending_operations -= 1
            self._refresh_pending()

    def _refresh_pending(self) -> None:
        pending = self._pending_operations > 0
        if not self.is_attached or self._show_pending == pending:
            return
        self._show_pending = pending
        self._sync_spinner_timer()
        self._render_indicator()

    def set_approval_mode(
        self,
        mode: str,
        *,
        unattended: bool = False,
        interactive: bool | None = None,
    ) -> None:
        next_interactive = self._approval_interactive if interactive is None else interactive
        if (
            mode == self._approval_mode
            and unattended == self._unattended
            and next_interactive == self._approval_interactive
        ):
            return
        self._approval_mode = mode
        self._unattended = unattended
        self._approval_interactive = next_interactive
        if not next_interactive:
            self._approval_hover = False
        self._render_indicator()

    def _in_approval_span(self, x: int, y: int) -> bool:
        return (
            y == 0
            and self._approval_span is not None
            and self._approval_span[0] <= x < self._approval_span[1]
        )

    def on_mouse_move(self, event: events.MouseMove) -> None:
        hovered = self._approval_interactive and self._in_approval_span(event.x, event.y)
        if hovered != self._approval_hover:
            self._approval_hover = hovered
            self._render_indicator()

    def on_leave(self, _event: events.Leave) -> None:
        if self._approval_hover:
            self._approval_hover = False
            self._render_indicator()

    def on_click(self, event: events.Click) -> None:
        if (
            event.button == 1
            and self._approval_interactive
            and self._in_approval_span(event.x, event.y)
        ):
            event.stop()
            self.post_message(self.ApprovalRequested())

    def set_reasoning(self, value: str | None, *, peak: bool = False) -> None:
        if value == self._reasoning and peak == self._reasoning_peak:
            return
        self._reasoning = value
        self._reasoning_peak = peak
        self._render_indicator()

    def set_session_controls(self, labels: tuple[str, ...]) -> None:
        unique_labels = tuple(dict.fromkeys(labels))
        if unique_labels == self._session_control_labels:
            return
        self._session_control_labels = unique_labels
        self._render_indicator()

    def set_subagent(self, agent: str | None) -> None:
        if agent == self._subagent:
            return
        self._subagent = agent
        self._render_indicator()

    def refresh_theme(self) -> None:
        self._frame = 0
        self._sync_spinner_timer(force=True)
        self._render_indicator()

    def _tick(self) -> None:
        theme = theme_for(self)
        self._frame = (self._frame + 1) % len(theme.spinner_frames)
        self._render_indicator()

    def _sync_spinner_timer(self, *, force: bool = False) -> None:
        if force and self._timer is not None:
            self._timer.stop()
            self._timer = None
        theme = theme_for(self)
        animated = len(theme.spinner_frames) > 1
        busy = self._activity in BUSY_ACTIVITIES or self._show_pending
        if animated and self._timer is None:
            self._timer = self.set_interval(
                theme.spinner_interval_seconds, self._tick, pause=not busy
            )
        elif self._timer is not None:
            if busy:
                self._timer.resume()
            else:
                self._timer.pause()

    def _render_indicator(self) -> None:
        theme = theme_for(self)
        accent = theme.accent
        busy = self._activity in BUSY_ACTIVITIES or self._show_pending
        ready = self._activity in {"idle", "completed"}
        failed = self._activity == "failed"
        mark = theme.spinner_frames[self._frame] if busy else theme.brand_mark
        label = ACTIVITY_LABELS.get(self._activity, self._activity.replace("_", " ").title())
        if self._show_pending and ready:
            label = "Working"
        elif self._subagent is not None and ready:
            subagent_status = self._subagent
            label = subagent_status.title()
            ready = subagent_status == "done"
            failed = subagent_status == "failed"
        if (
            self._activity == "waiting_model"
            and self._model_attempt is not None
            and self._model_max_attempts is not None
            and 2 <= self._model_attempt <= self._model_max_attempts
        ):
            label = f"{label} {self._model_attempt}/{self._model_max_attempts}"
        marker_style = theme.text_primary
        if busy or ready:
            marker_style = f"bold {accent}"
        elif failed:
            marker_style = f"bold {theme.failure}"
        content = Text()
        content.append(f"{mark} ", style=marker_style)
        for control_label in self._session_control_labels:
            content.append(control_label, style=f"bold {accent}")
            content.append(theme.section_separator, style=theme.text_lowlight)
        content.append(label, style=theme.text_primary)
        content.append(theme.section_separator, style=theme.text_lowlight)
        approval_style = (
            theme.danger
            if self._approval_mode == "full_auto"
            else theme.warning
            if self._approval_mode == "review"
            else theme.text_primary
        )
        hovered = self._approval_hover and self._approval_interactive
        mode_style = (
            theme.text_highlight
            if hovered and approval_style == theme.text_primary
            else f"bold {approval_style}"
            if hovered
            else approval_style
        )
        approval_text = approval_status_label(self._approval_mode, unattended=self._unattended)
        approval_start = content.cell_len
        if "/" in approval_text:
            mode_part, away_part = approval_text.split("/", 1)
            content.append(mode_part, style=mode_style)
            content.append("/", style=theme.text_lowlight)
            content.append(away_part, style=theme.text_highlight if hovered else theme.text_primary)
        else:
            content.append(approval_text, style=mode_style)
        self._approval_span = (approval_start, content.cell_len)
        if self._model:
            content.append(theme.section_separator, style=theme.text_lowlight)
            content.append(self._model, style=theme.text_primary)
        if self._reasoning:
            style = f"bold {accent}" if self._reasoning_peak else theme.text_primary
            content.append(theme.section_separator, style=theme.text_lowlight)
            content.append(self._reasoning, style=style)
        self.update(content, layout=False)


_CONTEXT_PROGRESS_WIDTH = 11


class StatusLine(Horizontal):
    def __init__(self) -> None:
        super().__init__()
        self._context_data: tuple[object, ...] = ()
        self._context_expanded = False
        self._context_width = 0
        self._context_budget: int | None = None
        self.used: int | None = None
        self._budget: int | None = None
        self._cache_hit_ratio: float | None = None
        self._cache_text = ""
        self._session: tuple[str | None, int] | None = None

    def compose(self) -> ComposeResult:
        yield ActivityIndicator()
        yield Static("", id="context-detail")

    @property
    def indicator(self) -> ActivityIndicator:
        return self.query_one(ActivityIndicator)

    def set_context(
        self,
        used: int | None,
        *,
        budget: int | None = None,
        session: str | None = None,
        epoch: int = 0,
        total: int | None = None,
        cached: int | None = None,
        pending: bool = False,
    ) -> None:
        context = (used, budget, session, epoch, total, cached, pending)
        if context == self._context_data:
            return
        self._context_data = context
        if used is None or self._session != (session, epoch):
            self._context_expanded = False
            self._cache_hit_ratio = None
        self._session = session, epoch
        self.used, self._budget = used, budget
        if total and cached is not None:
            self._cache_hit_ratio = cached / total
        rate = self._cache_hit_ratio
        self._cache_text = ""
        if total != 0:
            if rate is not None:
                self._cache_text = f"{rate:.1%} cached"
            elif pending:
                self._cache_text = "— cached"
        self._render_context()

    @on(events.Click, "#context-detail")
    def _toggle_context(self, event: events.Click) -> None:
        if event.button == 1:
            self._context_expanded = not self._context_expanded
            self._render_context()
            event.stop()

    @on(events.Enter, "#context-detail")
    @on(events.Leave, "#context-detail")
    def _context_hover_changed(self) -> None:
        self._render_context()

    def set_context_budget(self, budget: int | None) -> None:
        if budget == self._context_budget:
            return
        self._context_budget = budget
        self._render_context()

    def refresh_theme(self) -> None:
        self._render_context()

    def _render_context(self) -> None:
        detail = self.query_one("#context-detail", Static)
        used = self.used
        theme = theme_for(self)
        content = Text()
        if used is not None:
            marker = (
                theme.expanded_disclosure_marker
                if self._context_expanded
                else theme.collapsed_disclosure_marker
            )
            content.append(
                marker, style=theme.text_highlight if detail.mouse_hover else theme.text_lowlight
            )
            content.append(f" {format_compact_count(used)}")
            if self._context_expanded and self._cache_text:
                content.append(theme.inline_separator + self._cache_text)
            budget = self._context_budget or self._budget
            if budget is not None:
                ratio = used / budget
                completed = ceil(min(1.0, ratio) * _CONTEXT_PROGRESS_WIDTH)
                content.append(" ")
                content.append(theme.progress_filled_marker * completed, style=theme.accent)
                content.append(
                    theme.progress_empty_marker * (_CONTEXT_PROGRESS_WIDTH - completed),
                    style=theme.progress_track,
                )
                percentage_tone = theme.warning if ratio > 0.8 else theme.text_lowlight
                content.append(f" {ratio:.0%}", style=percentage_tone)
        content_width = content.cell_len
        detail.update(content, layout=content_width != self._context_width)
        self._context_width = content_width


_HEADER_MIN_GAP = 3


class BrandHeader(Static):
    """Session title and workspace docked at the top of the screen."""

    def __init__(self, *, initial_context: str, initial_workspace: str | None = None) -> None:
        super().__init__(id="brand-header")
        self._session_title = initial_context
        self._session_detail: str | None = None
        self._workspace = initial_workspace

    def on_mount(self) -> None:
        self._render_header()

    def on_resize(self, event: events.Resize) -> None:
        self._render_header()

    @property
    def context(self) -> tuple[str, str | None, str | None]:
        return self._session_title, self._session_detail, self._workspace

    def set_context(
        self,
        *,
        session_title: str | None = None,
        session_detail: str | None = None,
        workspace: str | None = None,
    ) -> None:
        if session_title is not None:
            self._session_title = session_title
        self._session_detail = session_detail
        if workspace is not None:
            self._workspace = workspace
        self._render_header()

    def refresh_theme(self) -> None:
        self._render_header()

    def _render_header(self) -> None:
        theme = theme_for(self)
        self.update(
            _brand_header_content(
                self._session_title,
                self._session_detail,
                self._workspace,
                width=self.size.width,
                theme=theme,
            ),
            layout=False,
        )


def _brand_header_content(
    session_title: str,
    session_detail: str | None,
    workspace: str | None,
    *,
    width: int,
    theme: TuiTheme = DEFAULT_TUI_THEME,
) -> Text:
    """Lay out the title and right-aligned workspace with workspace priority."""

    content = Text()
    content.append(f"{theme.brand_mark} ", style=f"bold {theme.accent}")
    title = label_text(session_title, theme=theme, style=theme.text_emphasis)
    if session_detail:
        title.append(theme.inline_separator, style=theme.text_lowlight)
        title.append(session_detail, style=theme.text_lowlight)
    if width <= 0:
        content.append_text(title)
        if workspace:
            content.append(" " * _HEADER_MIN_GAP)
            content.append(workspace, style=theme.text_lowlight)
        return content

    content.truncate(width, overflow="ellipsis")
    remaining = width - content.cell_len
    if remaining <= 0:
        return content

    if not workspace:
        title.truncate(remaining, overflow="ellipsis")
        content.append_text(title)
        return content

    workspace_width = cell_len(workspace)
    title_width = remaining - workspace_width - _HEADER_MIN_GAP
    if title_width > 0:
        title.truncate(title_width, overflow="ellipsis")
        content.append_text(title)
        content.append(" " * (width - content.cell_len - workspace_width))
        content.append(workspace, style=theme.text_lowlight)
        return content

    workspace_gap = min(_HEADER_MIN_GAP, max(1, remaining - workspace_width))
    workspace_text = Text(workspace, style=theme.text_lowlight)
    workspace_text.truncate(max(0, remaining - workspace_gap), overflow="ellipsis")
    content.append(" " * workspace_gap)
    content.append_text(workspace_text)
    return content


@dataclass(frozen=True, slots=True)
class HelpView:
    """Present caller-supplied shortcuts and commands in a searchable menu."""

    shortcuts: tuple[tuple[str, str, str, str], ...]
    references: tuple[tuple[str, str], ...]
    commands: tuple[tuple[str, str], ...]
    plugins: tuple[tuple[str, str], ...]

    def choices(self) -> tuple[Choice, ...]:
        return (
            *(
                Choice(f"shortcut:{i}:{side}", key, trailing=label, group="SHORTCUTS")
                for i, pair in enumerate(self.shortcuts)
                for side, (key, label) in enumerate((pair[:2], pair[2:]))
            ),
            *(
                Choice(
                    f"command:{name}",
                    name,
                    trailing=label,
                    group="COMMANDS",
                    description=(
                        "Type to filter; Space selects; "
                        "Enter opens folders or adds references; Esc closes."
                    ),
                )
                for name, label in self.references
            ),
            *(
                Choice(f"command:{name}", name, trailing=label, group="COMMANDS")
                for name, label in self.commands
            ),
            *(
                Choice(f"plugin-command:{name}", name, trailing=label, group="PLUGIN COMMANDS")
                for name, label in self.plugins
            ),
        )


class VersionLabel(Static):
    DEFAULT_CSS = """
    VersionLabel { width: 100%; height: 1; padding: 0 2; text-style: none; text-align: right; }
    """
