"""Tool call activity and result presentation."""

from datetime import UTC, datetime

from rich.cells import cell_len, split_text
from rich.text import Text
from textual import events
from textual.geometry import Size
from textual.timer import Timer
from textual.widgets import Static

from ouro.tui.runtime.models import AgentTreeNode, RuntimeToolCallActivity
from ouro.tui.runtime.status import format_duration
from ouro.tui.runtime.stream import (
    _FAILED_SUBAGENT_STATUSES,
    _subagent_execution_status,
    _subagent_task_status,
)
from ouro.tui.terminal.presentation import (
    ACTIVITY_LABELS,
    ToolLineState,
    ToolTextTone,
    present_tool,
)
from ouro.tui.terminal.rendering import RangeSelectionOnly
from ouro.tui.terminal.theme import TuiTheme, label_text, theme_for
from ouro.tui.terminal.wrapping import _SINGLE_LINE_TRANSLATION
from ouro.tui.workspace.conversation.history import ToolNavigationRequested

_SUBAGENT_ACTIVITY_LABELS = {
    **ACTIVITY_LABELS,
    "starting": "Dispatching",
    "queued": "Dispatching",
    "completed": "Done",
    "aborted": "Failed",
    "recoverable": "Failed",
}


_ACTIVE_TOOL_STATUSES = frozenset(
    {
        "streaming",
        "ready",
        "running",
        "cancelling",
        "waiting_child",
    }
)


_FAILED_TOOL_STATUSES = frozenset({"failed", "aborted"})


class ToolActivityRow(RangeSelectionOnly, Static):
    def __init__(
        self,
        tool: RuntimeToolCallActivity,
        *,
        run_id: str | None,
        agent: AgentTreeNode | None = None,
    ) -> None:
        clickable = _tool_is_clickable(tool, run_id=run_id)
        super().__init__(classes="tool-row clickable" if clickable else "tool-row")
        self._clickable = clickable
        self._hovered = False
        self.tool_call_id = tool.id
        self.run_id = run_id
        self._tool = tool
        self._agent = agent
        self._frame = 0
        self._prepared_text: tuple[Text, Text] | None = None
        self._prepared_theme: TuiTheme | None = None
        self._timer: Timer | None = None
        self._render_tool()

    def on_mount(self) -> None:
        self._sync_timer()
        self._render_tool(layout=False)

    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        if self._tool.status == "streaming":
            return 1
        return super().get_content_height(container, viewport, width)

    def on_resize(self) -> None:
        if self._tool.status == "streaming":
            self._render_tool(layout=False)

    def on_unmount(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def apply_tool(self, tool: RuntimeToolCallActivity) -> None:
        if tool == self._tool:
            return
        streaming = self._tool.status == tool.status == "streaming"
        self._tool = tool
        self._prepared_text = None
        self.tool_call_id = tool.id
        clickable = _tool_is_clickable(tool, run_id=self.run_id)
        if clickable != self._clickable:
            self._clickable = clickable
            self.set_class(clickable, "clickable")
        if not streaming:
            self._sync_timer()
        self._render_tool(layout=not streaming)

    def apply_agent(self, agent: AgentTreeNode) -> None:
        if agent == self._agent:
            return
        self._agent = agent
        self._prepared_text = None
        self._render_tool()

    @property
    def tool(self) -> RuntimeToolCallActivity:
        return self._tool

    @property
    def agent(self) -> AgentTreeNode | None:
        return self._agent

    def _sync_timer(self, *, force: bool = False) -> None:
        if not self.is_attached:
            return
        if force and self._timer is not None:
            self._timer.stop()
            self._timer = None
        theme = theme_for(self)
        should_animate = self._is_active and len(theme.spinner_frames) > 1
        if should_animate and self._timer is None:
            self._timer = self.set_interval(theme.spinner_interval_seconds, self._tick)
        elif not should_animate and self._timer is not None:
            self._timer.stop()
            self._timer = None

    @property
    def _is_active(self) -> bool:
        return self._tool.status in _ACTIVE_TOOL_STATUSES

    def _tick(self) -> None:
        self._frame = (self._frame + 1) % len(theme_for(self).spinner_frames)
        self._render_tool(layout=False)

    def refresh_theme(self) -> None:
        self._frame = 0
        self._sync_timer(force=True)
        self._render_tool(layout=False)

    def on_enter(self, _event: events.Enter) -> None:
        if self._clickable:
            self._hovered = True
            self._render_tool(layout=False)

    def on_leave(self, _event: events.Leave) -> None:
        if self._hovered:
            self._hovered = False
            self._render_tool(layout=False)

    def on_click(self, event: events.Click) -> None:
        if event.button == 1 and self.run_id is not None and self._tool.name == "SpawnAgent":
            self.post_message(
                ToolNavigationRequested(
                    parent_run_id=self.run_id,
                    parent_tool_call_id=self.tool_call_id,
                    parent_batch_id=self._tool.batch_id,
                )
            )
            event.stop()

    def _render_tool(self, *, layout: bool = True) -> None:
        theme = theme_for(self)
        if self._prepared_text is None or self._prepared_theme != theme:
            self._prepared_text = _prepare_tool_text(self._tool, theme=theme, agent=self._agent)
            self._prepared_theme = theme
        self.update(
            _render_tool_text(
                self._tool,
                self._prepared_text,
                frame=self._frame,
                theme=theme,
                highlighted=self._hovered,
                stream_width=self.size.width if self._tool.status == "streaming" else None,
            ),
            layout=layout,
        )


def _tool_activity_text(
    tool: RuntimeToolCallActivity,
    *,
    frame: int,
    theme: TuiTheme,
    agent: AgentTreeNode | None = None,
    highlighted: bool = False,
) -> Text:
    """Render one tool state without coupling it to a mounted widget."""
    return _render_tool_text(
        tool,
        _prepare_tool_text(tool, theme=theme, agent=agent),
        frame=frame,
        theme=theme,
        highlighted=highlighted,
    )


def _prepare_tool_text(
    tool: RuntimeToolCallActivity,
    *,
    theme: TuiTheme,
    agent: AgentTreeNode | None,
) -> tuple[Text, Text]:
    """Prepare data-dependent text once per activity, agent or theme change."""

    if tool.status == "streaming":
        return Text(tool.name, style=theme.text_lowlight), Text()

    presentation = present_tool(tool, theme=theme)
    is_spawn_agent = tool.name.casefold() == "spawnagent"
    subagent = agent if agent is not None and is_spawn_agent else None
    title = presentation.title or tool.name
    if subagent is not None:
        title = _subagent_identity(subagent, theme=theme)
    failed = (
        tool.is_error
        or tool.status in _FAILED_TOOL_STATUSES
        or (subagent is not None and subagent.status in _FAILED_SUBAGENT_STATUSES)
    )
    text = Text(no_wrap=True, overflow="ellipsis")
    text.append(
        label_text(title, theme=theme, style=theme.failure if failed else theme.text_lowlight)
    )
    if presentation.summary:
        text.append(
            f" {theme.inline_separator}{presentation.summary}",
            style=theme.text_lowlight,
        )
    if subagent is not None:
        status_label = _subagent_task_status(subagent)
        text.append(
            f"  {status_label}",
            style=(theme.failure if status_label == "failed" else theme.text_lowlight),
        )
    elif is_spawn_agent:
        status_label = _spawn_agent_preview_status(tool)
        text.append(
            f"  {status_label}",
            style=(theme.failure if status_label == "failed" else theme.text_lowlight),
        )
    header = text
    text = Text(no_wrap=True, overflow="ellipsis")
    line_styles: dict[ToolLineState, str] = {
        "pending": theme.text_lowlight,
        "active": theme.accent,
        "done": theme.accent,
        "muted": theme.text_lowlight,
    }
    part_styles: dict[ToolTextTone, str] = {
        "default": theme.text_lowlight,
        "muted": theme.text_lowlight,
        "added": theme.success,
        "removed": theme.failure,
    }
    for line in presentation.lines:
        text.append(f"\n  {line.marker} ", style=line_styles[line.state])
        for part in line.parts:
            style = part_styles[part.tone]
            text.append(part.text, style=style)
    if subagent is not None:
        _append_subagent_activity(text, subagent, theme=theme)
    elif is_spawn_agent:
        _append_subagent_preview(text, tool, theme=theme)
    return header, text


def _render_tool_text(
    tool: RuntimeToolCallActivity,
    prepared: tuple[Text, Text],
    *,
    frame: int,
    theme: TuiTheme,
    highlighted: bool,
    stream_width: int | None = None,
) -> Text:
    text = Text(no_wrap=True, overflow="ellipsis")
    if tool.status in _ACTIVE_TOOL_STATUSES:
        text.append(
            f"{theme.spinner_frames[frame % len(theme.spinner_frames)]} ",
            style=theme.accent,
        )
    text.append_text(prepared[0])
    elapsed = _tool_elapsed_seconds(tool)
    elapsed_label = format_duration(elapsed) if elapsed is not None else None
    separator = theme.inline_separator
    duration = f"{separator}{elapsed_label}" if elapsed_label and elapsed_label != "0ms" else ""
    if tool.status == "streaming" and tool.argument_stream_tail:
        tail = tool.argument_stream_tail.translate(_SINGLE_LINE_TRANSLATION)
        if stream_width is not None:
            available = max(0, stream_width - text.cell_len - cell_len(separator + duration))
            _, tail = split_text(tail, max(0, cell_len(tail) - available))
        if tail.strip():
            text.append(separator + tail, style=theme.text_lowlight)
    text.append(duration, style=theme.text_lowlight)
    if stream_width:
        text.truncate(stream_width)
    text.append_text(prepared[1])
    return theme.highlight_text(text) if highlighted else text


def _tool_is_clickable(tool: RuntimeToolCallActivity, *, run_id: str | None) -> bool:
    return run_id is not None and tool.name == "SpawnAgent" and tool.status != "streaming"


def _subagent_identity(agent: AgentTreeNode, *, theme: TuiTheme) -> str:
    nickname = agent.nickname.strip() if agent.nickname is not None else ""
    if nickname and nickname != agent.agent_name:
        return theme.inline_separator.join((agent.agent_name, nickname))
    return agent.agent_name


def _spawn_agent_preview_status(tool: RuntimeToolCallActivity) -> str:
    """Project the stable header shape before the durable Agent node exists."""

    if tool.is_error or tool.status in _FAILED_TOOL_STATUSES:
        return "failed"
    if tool.status == "completed":
        if tool.arguments.get("execution_mode", "async") != "async":
            return "done"
    return _subagent_execution_status(tool.arguments.get("execution_mode", "async"))


def _append_subagent_preview(
    text: Text,
    tool: RuntimeToolCallActivity,
    *,
    theme: TuiTheme,
) -> None:
    description = tool.arguments.get("description")
    if not isinstance(description, str) or not description.strip():
        return
    if tool.is_error or tool.status in _FAILED_TOOL_STATUSES:
        label = "Failed"
    elif tool.status == "completed" and tool.arguments.get("execution_mode", "async") != "async":
        label = "Done"
    else:
        label = "Dispatching"
    _append_subagent_detail(text, label, description.strip(), theme=theme)


def _append_subagent_activity(
    text: Text,
    agent: AgentTreeNode,
    *,
    theme: TuiTheme,
) -> None:
    activity = agent.activity
    activity_name = activity.activity if activity is not None else agent.status
    label = _SUBAGENT_ACTIVITY_LABELS.get(
        activity_name,
        activity_name.replace("_", " ").title(),
    )
    _append_subagent_detail(text, label, agent.task_description, theme=theme)


def _append_subagent_detail(
    text: Text,
    label: str,
    description: str,
    *,
    theme: TuiTheme,
) -> None:
    text.append(
        f"\n  └ {label}{theme.inline_separator}{description}",
        style=theme.text_lowlight,
    )


def is_terminal_tool(tool: RuntimeToolCallActivity) -> bool:
    return tool.status in {
        "completed",
        "failed",
        "aborted",
        "unknown_outcome",
    }


def _tool_elapsed_seconds(tool: RuntimeToolCallActivity) -> float | None:
    if tool.started_at is None:
        return None
    ended_at = tool.ended_at or datetime.now(UTC)
    elapsed = max(0.0, (ended_at - tool.started_at).total_seconds())
    return elapsed if elapsed > 0 else None
