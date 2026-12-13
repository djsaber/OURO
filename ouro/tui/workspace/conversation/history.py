"""Display virtual transcript rows and coordinate selection and disclosure."""

from collections.abc import Iterable
from dataclasses import replace

from textual import events
from textual.events import Resize
from textual.geometry import Size
from textual.message import Message
from textual.scroll_view import ScrollView
from textual.selection import Selection
from textual.strip import Strip

from ouro.tui.runtime.models import AgentTreeNode, RuntimeToolCallActivity
from ouro.tui.runtime.status import RunPresentation
from ouro.tui.terminal.rendering import MessageCopyRequested, RangeSelectionOnly
from ouro.tui.terminal.theme import theme_for
from ouro.tui.workspace.conversation import renderer
from ouro.tui.workspace.conversation.buffer import HistoryBuffer
from ouro.tui.workspace.conversation.history_models import (
    ConversationHistoryState,
    MessageSource,
    ReasoningLayout,
    ToolActivityRenderer,
    TranscriptEntry,
)
from ouro.tui.workspace.conversation.layout import HistoryRenderer
from ouro.tui.workspace.conversation.renderer import (
    _HISTORY_ACTION,
    _LABEL_ACTION,
    _apply_selection_style,
    _highlight_message_row,
)


class MessageSourceRequested(Message):
    """The source label of an agent message requested its originating session."""

    def __init__(self, source: MessageSource) -> None:
        super().__init__()
        self.source = source


class ToolNavigationRequested(Message):
    """A SpawnAgent tool presentation requested its durable child Session."""

    def __init__(
        self, *, parent_run_id: str, parent_tool_call_id: str, parent_batch_id: str | None = None
    ) -> None:
        super().__init__()
        self.parent_run_id = parent_run_id
        self.parent_tool_call_id = parent_tool_call_id
        self.parent_batch_id = parent_batch_id


class ConversationHistory(RangeSelectionOnly, ScrollView, can_focus=False):
    """Line-buffered rendering for immutable persisted conversation history.

    Logical entries own visibility before rendering. Only visible entries need
    row geometry; expanding a trace fills its missing rows through the same
    render owner used by loading, streaming and reflow. Compatible rows survive
    visibility changes. Mutable output remains in the live widgets below.
    """

    DEFAULT_CSS = """
    ConversationHistory {
        background: $surface;
        color: $foreground;
        overflow-y: scroll;
    }
    """

    class ToggleReasoningRequested(Message):
        def __init__(self, entry_index: int) -> None:
            super().__init__()
            self.entry_index = entry_index

    class ToggleTraceRequested(Message):
        def __init__(self, entry_index: int) -> None:
            super().__init__()
            self.entry_index = entry_index

    class PrefixRendered(Message):
        def __init__(self, line_delta: int, revision: int) -> None:
            super().__init__()
            self.line_delta = line_delta
            self.revision = revision

    def __init__(
        self,
        render_tool: ToolActivityRenderer,
        *,
        reasoning_expanded: bool = True,
        collapse_traces: bool = True,
    ) -> None:
        super().__init__(id="conversation-history")
        self.buffer = HistoryBuffer(
            reasoning_expanded=reasoning_expanded, collapse_traces=collapse_traces
        )
        self.renderer = HistoryRenderer(self, self.buffer, render_tool, self.PrefixRendered)
        self._label_hovered = False
        self.display = False

    @property
    def entries(self) -> tuple[TranscriptEntry, ...]:
        return tuple(self.buffer.items)

    @property
    def render_complete(self) -> bool:
        return (
            self.buffer.rendered_count == len(self.buffer.items)
            and not self.buffer.prefix_pending
            and not self.renderer.render_active
            and not self.buffer.visibility_pending
            and not self.buffer.full_render_pending
        )

    def on_conversation_history_prefix_rendered(self, message: PrefixRendered) -> None:
        if message.revision != self.buffer.revision:
            message.stop()

    @property
    def rendered_text(self) -> str:
        return "\n".join(line.text.rstrip() for line in self.buffer.lines)

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        return selection.extract(self.rendered_text), "\n"

    def render_line(self, y: int) -> Strip:
        """Render one line with source offsets and any active selection.

        Prepared rows acquire Textual caches only when visible. Source offsets
        let Screen translate a drag gesture into text offsets.
        """
        source_y = self.scroll_offset.y + y
        width = self.scrollable_content_region.width
        if source_y >= len(self.buffer.lines):
            return Strip.blank(width, self.rich_style)
        key = source_y, self.scroll_offset.x, width
        if key in self.renderer.cache:
            line = self.renderer.cache[key]
        else:
            line = renderer.materialize_line(self.buffer.lines[source_y])
            line = line.crop_extend(key[1], key[1] + width, self.rich_style)
            self.renderer.cache[key] = line
        hovered = self.renderer.hovered_entry
        if hovered is not None and self.buffer.entry_at_row(source_y) == hovered:
            kind = self.buffer.items[hovered].kind
            if kind in {"assistant", "user", "harness", "command"}:
                line = _highlight_message_row(
                    line, label=self._label_hovered, theme=theme_for(self)
                )
        line = line.apply_style(self.rich_style)
        selection = self.text_selection
        if selection is not None and (span := selection.get_span(source_y)) is not None:
            line = _apply_selection_style(
                line,
                *span,
                self.screen.get_component_rich_style("screen--selection", partial=True),
            )
        return line.apply_offsets(0, source_y)

    def notify_style_update(self) -> None:
        super().notify_style_update()
        self.renderer.cache.clear()

    def get_content_width(self, container: Size, viewport: Size) -> int:
        return self.virtual_size.width if self.renderer.size_known else container.width

    def _action_entry(self, event: events.MouseEvent) -> int | None:
        """Resolve a marked cell against the currently displayed row geometry."""
        if event.style is None or not event.style.meta.get(_HISTORY_ACTION):
            return None
        offset = event.get_content_offset(self)
        if offset is None:
            return None
        row = self.scroll_offset.y + offset.y
        if not 0 <= row < len(self.buffer.lines):
            return None
        return self.buffer.entry_at_row(row)

    def on_click(self, event: events.Click) -> None:
        if event.button != 1 or event.style is None:
            return
        entry_index = self._action_entry(event)
        if entry_index is not None:
            entry = self.buffer.items[entry_index]
            if event.style.meta.get(_HISTORY_ACTION) == _LABEL_ACTION and entry.message_source:
                # Textual also emits a click when a drag ends on the same widget.
                if self.text_selection is None:
                    self.post_message(MessageSourceRequested(entry.message_source))
            elif entry.kind == "run":
                self.post_message(self.ToggleTraceRequested(entry_index))
            elif entry.kind == "assistant":
                self.post_message(self.ToggleReasoningRequested(entry_index))
            elif entry.tool is not None and entry.run_id is not None:
                self.post_message(
                    ToolNavigationRequested(
                        parent_run_id=entry.run_id,
                        parent_tool_call_id=entry.tool.id,
                        parent_batch_id=entry.tool.batch_id,
                    )
                )
            else:
                return
            event.stop()
        elif event.style.link:
            self.app.open_url(event.style.link)

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button != 3 or event.style is None or self.screen.get_selected_text() is not None:
            return
        entry_index = self._action_entry(event)
        if entry_index is None:
            return
        entry = self.buffer.items[entry_index]
        if entry.kind not in {"user", "harness", "command"}:
            return
        event.prevent_default()
        event.stop()
        self.post_message(MessageCopyRequested(entry.text))

    def on_mouse_move(self, event: events.MouseMove) -> None:
        action = event.style.meta.get(_HISTORY_ACTION) if event.style else None
        self._set_hovered_entry(self._action_entry(event), label=action == _LABEL_ACTION)

    def on_leave(self, _event: events.Leave) -> None:
        self._set_hovered_entry(None)

    def _set_hovered_entry(self, entry_index: int | None, *, label: bool = False) -> None:
        previous = self.renderer.hovered_entry
        if previous == entry_index and self._label_hovered == label:
            return
        self.renderer.hovered_entry = entry_index
        self._label_hovered = label
        for changed in (previous, entry_index):
            if changed is not None and self.buffer.items[changed].kind in {"run", "tool"}:
                self.renderer.rerender_entry(changed)
        self.refresh()

    def replace(self, entries: Iterable[TranscriptEntry]) -> None:
        self.renderer.hovered_entry = None
        self.buffer.trace_collapsed_by_run.clear()
        self.buffer.reasoning_expanded_by_entry.clear()
        if self.renderer.reset(list(entries)):
            self.renderer.render_entries()
        elif self.buffer.items:
            self.call_after_refresh(self.renderer.render_entries)

    def take_state(self) -> ConversationHistoryState | None:
        """Detach the current rendered history for reuse by its owning Session."""

        if not self.buffer.items:
            return None
        self._set_hovered_entry(None)
        state = ConversationHistoryState(
            entries=self.buffer.items,
            pieces=self.buffer.pieces,
            piece_line_starts=self.buffer.piece_line_starts,
            piece_indexes_by_entry=self.buffer.piece_indexes_by_entry,
            user_lines=self.buffer.user_lines,
            lines=self.buffer.lines,
            last_visible_kind=self.buffer.last_visible_kind,
            widest_line_width=self.buffer.widest_line_width,
            render_width=self.buffer.render_width,
            rendered_count=0 if self.buffer.prefix_pending else self.buffer.rendered_count,
            reasoning_expanded=self.buffer.reasoning_expanded,
            reasoning_expanded_by_entry=self.buffer.reasoning_expanded_by_entry,
            theme=self.renderer.render_theme or theme_for(self),
            collapse_traces=self.buffer.collapse_traces,
            trace_collapsed_by_run=self.buffer.trace_collapsed_by_run,
        )
        revision = self.buffer.revision + 1
        self.buffer = HistoryBuffer(
            reasoning_expanded=self.buffer.reasoning_expanded,
            collapse_traces=self.buffer.collapse_traces,
        )
        self.buffer.revision = revision
        self.renderer.buffer = self.buffer
        self.renderer.pending_history_state = None
        self.renderer.cache.clear()
        self.virtual_size = Size(0, 0)
        self.display = False
        return state

    async def load(
        self,
        entries: Iterable[TranscriptEntry],
        *,
        reusable_state: ConversationHistoryState | None = None,
        wait_for_render: bool = True,
    ) -> None:
        """Install canonical entries; the render owner prepares their row geometry."""
        self.buffer.revision += 1
        self.buffer.prefix_pending = 0
        self.buffer.prepared_reasoning.clear()
        self.renderer.pending_history_state = None
        self.buffer.visibility_pending = False
        self.renderer.render_failed = False
        self.renderer.hovered_entry = None
        self.buffer.trace_collapsed_by_run = (
            dict(reusable_state.trace_collapsed_by_run) if reusable_state is not None else {}
        )
        materialized = list(entries)
        rendered = self.renderer.restore_state(reusable_state, materialized)
        if rendered is None:
            self.buffer.reasoning_expanded_by_entry.clear()
            self.renderer.reset(materialized)
            if not self.renderer.size_known or self.scrollable_content_region.width <= 0:
                self.renderer.pending_history_state = reusable_state
        else:
            self.buffer.rendered_count = rendered
        self.buffer.full_render_pending = False
        self.buffer.visibility_pending = rendered is not None and any(
            self.buffer.entry_needs_render(index) and not self.buffer.trace_entry_hidden(index)
            for index in range(self.buffer.rendered_count)
        )
        if self.buffer.rendered_count < len(self.buffer.items) or self.buffer.visibility_pending:
            self.renderer.schedule(rebuild=False)
        if wait_for_render:
            await self.wait_until_rendered()

    def append(
        self,
        entry: TranscriptEntry,
        *,
        reasoning_expanded: bool | None = None,
        reasoning_layout: ReasoningLayout | None = None,
    ) -> None:
        index = self.buffer.register_entry(entry, reasoning_expanded=reasoning_expanded)
        if reasoning_layout is not None:
            self.buffer.prepared_reasoning[index] = reasoning_layout
        self.renderer.render_append()

    def append_many(self, entries: Iterable[TranscriptEntry]) -> None:
        """Register content before scheduling any expensive layout work."""
        for entry in entries:
            self.buffer.register_entry(entry)
        self.renderer.render_append()

    def prepend(self, entries: tuple[TranscriptEntry, ...]) -> None:
        """Register an older page; the existing render owner fills the prefix."""
        if not entries:
            return
        self._set_hovered_entry(None)
        changed = self.buffer.prepend(entries)
        self.renderer.cache.clear()
        self.renderer.sync_virtual_size()
        self.refresh(layout=True)
        for index in changed:
            self.renderer.rerender_entry(index)
        self.display = True
        self.renderer.schedule(rebuild=False)

    async def wait_until_rendered(self) -> None:
        """Wait for this content's pending layout, without owning its lifetime."""
        while self.is_mounted and not self.renderer.render_failed:
            if self.render_complete:
                return
            self.renderer.schedule(rebuild=False)
            await self.renderer.render_idle.wait()
            if self.render_complete:
                return
            if not self.is_mounted or self.renderer.render_failed:
                break
            await self.wait_for_refresh()
        raise RuntimeError("Session history layout did not complete")

    def update_run(self, run: RunPresentation) -> bool:
        """Reconcile an existing summary without changing its history boundary."""
        index = self.buffer.run_entry_indexes.get(run.run_id)
        if index is None:
            return False
        entry = self.buffer.items[index]
        if entry.run != run:
            self.buffer.items[index] = replace(entry, run=run)
            if not self.renderer.rerender_entry(index):
                self.renderer.render_entries()
        return True

    def update_tools(
        self,
        tools: Iterable[RuntimeToolCallActivity],
        *,
        run_id: str | None,
    ) -> frozenset[str]:
        matched, changed = self.buffer.update_tools(tools, run_id=run_id)
        self._refresh_entries(changed)
        return matched

    def update_agents(self, agents: Iterable[AgentTreeNode]) -> None:
        self._refresh_entries(self.buffer.update_agents(agents))

    def _refresh_entries(self, changed: list[int]) -> None:
        if changed and not all(self.renderer.rerender_entry(index) for index in changed):
            self.renderer.render_entries()

    def refresh_theme(self) -> None:
        self.renderer.render_failed = False
        self.renderer.schedule()

    async def wait_for_theme_refresh(self) -> None:
        """Wait until the latest coalesced theme render reaches the visible buffer."""

        await self.renderer.render_idle.wait()

    async def set_reasoning_expanded(self, expanded: bool, *, above_line: int) -> int:
        """Prepare changed reasoning bodies once, preserving the review anchor."""
        if (
            self.buffer.reasoning_expanded == expanded
            and not self.buffer.reasoning_expanded_by_entry
        ):
            return 0
        before, boundary = self.buffer.height_before(above_line)
        self.buffer.reasoning_expanded = expanded
        self.buffer.reasoning_expanded_by_entry.clear()
        await self._apply_visibility()
        return self.buffer.entry_line(boundary) - before

    async def toggle_reasoning(self, entry_index: int) -> None:
        """Toggle one reasoning entry without changing the global display default."""
        if self.buffer.toggle_reasoning(entry_index):
            await self._apply_visibility()

    def on_resize(self, event: Resize) -> None:
        size_was_known = self.renderer.size_known
        if event.size.width:
            self.renderer.size_known = True
        width = self.scrollable_content_region.width
        if (
            self.buffer.items
            and width > 0
            and (
                not size_was_known
                or width != self.buffer.render_width
                or self.buffer.rendered_count < len(self.buffer.items)
            )
        ):
            self.renderer.schedule(
                rebuild=self.buffer.rendered_count > 0 and width != self.buffer.render_width
            )

    async def toggle_trace(self, entry_index: int) -> int:
        """Prepare newly visible content before publishing the changed geometry."""
        if not self.buffer.toggle_trace(entry_index):
            return 0
        before = self.buffer.entry_line(entry_index)
        await self._apply_visibility()
        return self.buffer.entry_line(entry_index) - before

    async def _apply_visibility(self) -> None:
        if not self.buffer.items:
            return
        self.renderer.render_revision += 1
        self.buffer.visibility_pending = True
        self.renderer.schedule(rebuild=False)
        await self.wait_until_rendered()

    async def set_collapse_traces(self, collapsed: bool, *, above_line: int) -> int:
        """Apply the default while retaining explicit per-Run choices."""
        if self.buffer.collapse_traces == collapsed:
            return 0
        before, boundary = self.buffer.height_before(above_line)
        self.buffer.collapse_traces = collapsed
        await self._apply_visibility()
        return self.buffer.entry_line(boundary) - before
