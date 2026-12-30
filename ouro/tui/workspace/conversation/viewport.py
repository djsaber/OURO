from bisect import bisect_left, bisect_right
from dataclasses import replace

from textual import events
from textual.containers import VerticalScroll
from textual.geometry import Size, Spacing
from textual.layout import DockArrangeResult
from textual.message import Message

from ouro.tui.terminal.rendering import RangeSelectionOnly
from ouro.tui.workspace.conversation.history import ConversationHistory


class TranscriptViewport(RangeSelectionOnly, VerticalScroll):
    """Anchor a changing transcript to the tail or the reader's review position."""

    class HistoryTopReached(Message):
        """Upward navigation reached the start of the loaded history."""

    def __init__(self, history: ConversationHistory) -> None:
        super().__init__(id="conversation")
        self._follow_tail = True
        self._restored_scroll_y: float | None = None
        self._history = history
        self._layout_context = (history.buffer, history.buffer.revision, Size())
        self._tail_floor = 0
        self._last_bottom = 0

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        if not event.ctrl and not event.shift and self.scroll_y <= 0:
            self.release_anchor()
            self.post_message(self.HistoryTopReached())
            event.stop()

    def action_page_up(self) -> None:
        if self.scroll_y <= 0:
            self.release_anchor()
            self.post_message(self.HistoryTopReached())
        else:
            self.scroll_page_up(animate=False)

    def action_page_down(self) -> None:
        self.scroll_page_down(animate=False)

    def action_scroll_up(self) -> None:
        if self.scroll_y <= 0:
            self.release_anchor()
            self.post_message(self.HistoryTopReached())
        else:
            super().action_scroll_up()

    async def on_conversation_history_prefix_rendered(
        self, message: ConversationHistory.PrefixRendered
    ) -> None:
        if not self._follow_tail:
            await self.stop_animation("scroll_y", complete=False)
            self._restore_scroll_y(self.scroll_y + message.line_delta)

    def arrange(self, size: Size, optimal: bool = False) -> DockArrangeResult:
        """Resolve the scroll position from the viewport used by this layout pass.

        Dynamic siblings change the conversation's height. Scroll correction must use
        this pass's ``size`` so child placement and scrolling reach the screen as one
        coherent frame. A later resize callback is already one frame too late.
        """

        arrangement = super().arrange(size, optimal)
        if not optimal:
            bottom = arrangement.total_region.bottom
            max_scroll_y = max(0, bottom - size.height)
            buffer = self._history.buffer
            context = (buffer, buffer.revision, self.app.size)
            if context != self._layout_context or bottom < self._last_bottom:
                self._tail_floor = 0
            self._layout_context = context
            self._last_bottom = bottom
            if max_scroll_y < self._tail_floor < bottom:
                space = Spacing(0, 0, self._tail_floor - max_scroll_y, 0)
                arrangement = replace(
                    arrangement, scroll_spacing=arrangement.scroll_spacing + space
                )
                max_scroll_y = self._tail_floor
            else:
                self._tail_floor = 0
            scroll_y: float
            if self._follow_tail:
                scroll_y = max_scroll_y
            elif self._restored_scroll_y is not None:
                scroll_y = min(self._restored_scroll_y, max_scroll_y)
                if self._history.render_complete:
                    # Reflow may measure several viewport sizes in one frame.
                    # Keep the original offset until the final layout is published.
                    self.call_after_refresh(self._finish_scroll_restore, self._restored_scroll_y)
            else:
                scroll_y = min(self.scroll_y, max_scroll_y)
            self.set_scroll(None, scroll_y)
            self.scroll_target_y = scroll_y
        return arrangement

    def _finish_scroll_restore(self, scroll_y: float) -> None:
        if self._restored_scroll_y == scroll_y and self._history.render_complete:
            self._restored_scroll_y = None

    def preserve_interaction_tail(self) -> None:
        """Let new output fill the rows released by a dismissed interaction."""
        if self._follow_tail:
            buffer = self._history.buffer
            self._layout_context = (buffer, buffer.revision, self.app.size)
            self._tail_floor = self.scroll_offset.y

    def _clear_tail_floor(self) -> None:
        if self._tail_floor:
            self._tail_floor = 0
            self.refresh(layout=True)

    def anchor(self, anchor: bool = True) -> None:
        self._clear_tail_floor()
        self._follow_tail = anchor
        self._restored_scroll_y = None
        if anchor:
            self.scroll_end(immediate=True, animate=False)

    def release_anchor(self) -> None:
        self._clear_tail_floor()
        self._follow_tail = False
        self._restored_scroll_y = None
        self.scroll_target_y = self.scroll_y

    def held_scroll_y(self) -> float | None:
        """Return a restorable offset only while the user is reviewing history."""

        if self._follow_tail:
            return None
        return self._restored_scroll_y if self._restored_scroll_y is not None else self.scroll_y

    def _restore_scroll_y(self, scroll_y: float) -> None:
        """Resolve a saved offset against the destination transcript's first layout."""

        self._follow_tail = False
        self._restored_scroll_y = max(0.0, scroll_y)
        self.set_scroll(None, self._restored_scroll_y)
        self.refresh(layout=True)

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if (
            not self._follow_tail
            and self._restored_scroll_y is None
            and round(old_value) > 0
            and round(new_value) == 0
        ):
            self.post_message(self.HistoryTopReached())
        if (
            not self._follow_tail
            and self._restored_scroll_y is None
            and new_value >= self.max_scroll_y
        ):
            self._clear_tail_floor()
            self._follow_tail = True

    def on_mount(self) -> None:
        self.anchor()

    def scroll_to_user_turn(self, index: int) -> None:
        historical_lines = self._history.buffer.user_lines
        if 0 <= index < len(historical_lines):
            self.release_anchor()
            self.scroll_to(y=historical_lines[index], animate=False)

    def scroll_to_previous_turn(self, *, by_run: bool = False) -> bool:
        historical_lines = (
            self._history.buffer.run_lines if by_run else self._history.buffer.user_lines
        )
        index = bisect_left(historical_lines, self.scroll_y) - 1
        if index < 0:
            return False
        self.release_anchor()
        self.scroll_to(y=historical_lines[index], animate=False)
        return True

    def scroll_to_next_turn(self, *, by_run: bool = False) -> None:
        historical_lines = (
            self._history.buffer.run_lines if by_run else self._history.buffer.user_lines
        )
        index = bisect_right(historical_lines, self.scroll_y)
        if index < len(historical_lines):
            self.release_anchor()
            self.scroll_to(y=historical_lines[index], animate=False)
        else:
            self.anchor()
