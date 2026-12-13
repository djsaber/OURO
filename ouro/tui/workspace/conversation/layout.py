"""Schedule and publish incremental row layout for a conversation viewport."""

import asyncio
from collections.abc import Callable
from dataclasses import replace

from rich.console import Console, ConsoleOptions
from textual.cache import LRUCache
from textual.geometry import Size
from textual.message import Message
from textual.scroll_view import ScrollView
from textual.strip import Strip
from textual.worker import Worker

from ouro.tui.terminal.theme import TuiTheme, theme_for
from ouro.tui.workspace.conversation.buffer import HistoryBuffer
from ouro.tui.workspace.conversation.history_models import (
    _INPUT_MESSAGE_KINDS,
    ConversationHistoryState,
    ToolActivityRenderer,
    TranscriptEntry,
    _EntryRenderRequest,
    _Piece,
    _RenderedEntry,
)
from ouro.tui.workspace.conversation.markdown_stream import _BACKGROUND_MARKDOWN_CHARS
from ouro.tui.workspace.conversation.renderer import (
    _render_entry_requests,
)

_LOAD_CHUNK_ENTRIES = 16


class HistoryRenderer:
    def __init__(
        self,
        owner: ScrollView,
        buffer: HistoryBuffer,
        render_tool: ToolActivityRenderer,
        prefix_rendered: Callable[[int, int], Message],
    ) -> None:
        self.owner = owner
        self.buffer = buffer
        self.prefix_rendered = prefix_rendered
        self.cache: LRUCache[tuple[int, int, int], Strip] = LRUCache(1024)
        self.render_tool = render_tool
        self.size_known = False
        self.hovered_entry: int | None = None
        self.pending_history_state: ConversationHistoryState | None = None
        self.render_failed = False
        self.render_theme: TuiTheme | None = None
        self.render_revision = 0
        self.render_active = False
        self.render_idle = asyncio.Event()
        self.render_idle.set()

    def restore_state(
        self,
        state: ConversationHistoryState | None,
        entries: list[TranscriptEntry],
    ) -> int | None:
        """Consume compatible state and return the first unrendered entry."""

        width = self.owner.scrollable_content_region.width
        if (
            state is None
            or not self.size_known
            or width <= 0
            or state.render_width != width
            or state.reasoning_expanded != self.buffer.reasoning_expanded
            or state.theme != theme_for(self.owner)
        ):
            return None

        shared = 0
        for cached, current in zip(state.entries[: state.rendered_count], entries, strict=False):
            if not self.buffer.same_entry_boundary(cached, current):
                break
            shared += 1

        self.buffer.items = state.entries
        self.buffer.refresh_traces()
        self.buffer.pieces = state.pieces
        self.buffer.piece_line_starts = state.piece_line_starts
        self.buffer.piece_indexes_by_entry = state.piece_indexes_by_entry
        self.buffer.user_lines = state.user_lines
        self.buffer.lines = state.lines
        self.buffer.last_visible_kind = state.last_visible_kind
        self.buffer.widest_line_width = state.widest_line_width
        self.buffer.render_width = state.render_width
        self.render_theme = state.theme
        self.buffer.rendered_count = min(shared, state.rendered_count)
        self.buffer.reasoning_expanded_by_entry = state.reasoning_expanded_by_entry

        if shared < len(self.buffer.items):
            self.buffer.items = self.buffer.items[:shared]
            self.buffer.pieces = [
                piece for piece in self.buffer.pieces if piece.entry_index < shared
            ]
            self.buffer.reasoning_expanded_by_entry = {
                index: expanded
                for index, expanded in self.buffer.reasoning_expanded_by_entry.items()
                if index < shared
            }
            self.rebuild()

        cached_prefix = self.buffer.items
        changed_indexes: list[int] = []
        merged_prefix: list[TranscriptEntry] = []
        for index, (cached, current) in enumerate(
            zip(cached_prefix, entries[:shared], strict=True)
        ):
            merged = current
            if current.kind == "tool" and current.agent is None and cached.agent is not None:
                merged = replace(current, agent=cached.agent)
            merged_prefix.append(merged)
            if merged != cached:
                changed_indexes.append(index)
        self.buffer.items = [*merged_prefix, *entries[shared:]]
        self.buffer.refresh_traces()
        self.buffer.index_tools()
        for index in changed_indexes:
            if not self.rerender_entry(index):
                return None
        if (
            self.buffer.trace_visibility_dirty
            or state.collapse_traces != self.buffer.collapse_traces
        ):
            self.rebuild()
        self.cache.clear()
        self.owner.display = bool(self.buffer.items)
        self.sync_virtual_size()
        self.owner._box_model_cache.clear()
        self.owner.refresh(layout=True)
        return shared

    def write_entries(self, start: int, stop: int) -> None:
        """Prepare visible entries[start:stop] and publish their geometry."""
        for index in range(start, stop):
            if self.buffer.trace_entry_hidden(index):
                continue
            entry = self.buffer.items[index]
            self.write_entry(
                entry,
                entry_index=index,
            )
        self.sync_virtual_size()

    def render_append(self) -> None:
        if self.render_failed:
            return
        self.owner.display = bool(self.buffer.items)
        remaining = tuple(self.buffer.items[self.buffer.rendered_count :])
        if (
            not self.render_active
            and not self.buffer.prefix_pending
            and self.size_known
            and self.owner.scrollable_content_region.width > 0
            and not self.requires_background_render(remaining)
        ):
            self.write_entries(self.buffer.rendered_count, len(self.buffer.items))
            self.buffer.rendered_count = len(self.buffer.items)
            self.buffer.render_width = self.owner.scrollable_content_region.width
            self.render_theme = theme_for(self.owner)
        elif remaining:
            self.schedule(rebuild=False)

    @staticmethod
    def requires_background_render(entries: tuple[TranscriptEntry, ...]) -> bool:
        if len(entries) > 1:
            return True
        if any(entry.tool is not None for entry in entries):
            return True
        return sum(len(entry.text) + len(entry.reasoning) for entry in entries) >= (
            _BACKGROUND_MARKDOWN_CHARS
        )

    def schedule(self, *, rebuild: bool = True) -> None:
        """Coalesce theme and geometry changes through the same render owner."""

        if rebuild:
            self.render_revision += 1
            self.buffer.full_render_pending = bool(self.buffer.items)
        if (
            not self.buffer.items
            or not self.owner.is_mounted
            or self.render_active
            or self.render_failed
        ):
            return
        self.render_active = True
        self.render_idle.clear()
        _worker: Worker[None] = self.owner.run_worker(
            self._render,
            group="conversation-history",
        )

    async def _render(self) -> None:
        """Own cold, incremental, theme and geometry rendering in one worker."""
        try:
            while self.buffer.items:
                width = self.owner.scrollable_content_region.width
                if width <= 0 or not self.size_known:
                    return
                if self.pending_history_state is not None:
                    state, self.pending_history_state = self.pending_history_state, None
                    restored = self.restore_state(state, self.buffer.items)
                    if restored is not None:
                        self.buffer.rendered_count = restored
                        self.buffer.visibility_pending = any(
                            self.buffer.entry_needs_render(index)
                            and not self.buffer.trace_entry_hidden(index)
                            for index in range(restored)
                        )
                revision = self.buffer.revision, self.render_revision
                rebuild = self.buffer.full_render_pending or (
                    self.buffer.rendered_count > 0 and width != self.buffer.render_width
                )
                prefix = self.buffer.prefix_pending
                visibility = self.buffer.visibility_pending
                start = 0 if rebuild or prefix or visibility else self.buffer.rendered_count
                stop = (
                    min(prefix + 1, self.buffer.rendered_count)
                    if prefix and not rebuild and not visibility
                    else len(self.buffer.items)
                )
                if start == stop:
                    return
                requests = self.render_requests(
                    tuple(self.buffer.items[start:stop]),
                    start_index=start,
                    missing_only=visibility and not rebuild and not prefix,
                )
                console = self.owner.app.console
                try:
                    rendered: list[_RenderedEntry] = []
                    # Consecutive batches share one width and execute serially off the UI loop.
                    contexts: dict[TuiTheme, tuple[Console, ConsoleOptions]] = {}
                    options = console.options.update_width(max(width, 1))
                    for offset in range(0, len(requests), _LOAD_CHUNK_ENTRIES):
                        rendered.extend(
                            await asyncio.to_thread(
                                _render_entry_requests,
                                requests[offset : offset + _LOAD_CHUNK_ENTRIES],
                                render_tool=self.render_tool,
                                console=console,
                                options=options,
                                render_contexts=contexts,
                            )
                        )
                        if (
                            revision != (self.buffer.revision, self.render_revision)
                            or self.owner.scrollable_content_region.width != width
                        ):
                            break
                except Exception:  # noqa: BLE001 - isolate this history renderer.
                    if revision != (self.buffer.revision, self.render_revision):
                        continue
                    self.render_failed = True
                    self.owner.notify(
                        "Could not display this conversation. Reopen it to try again.",
                        severity="error",
                        markup=False,
                    )
                    return
                if (
                    revision != (self.buffer.revision, self.render_revision)
                    or self.owner.scrollable_content_region.width != width
                    or requests
                    != self.render_requests(
                        tuple(self.buffer.items[start:stop]),
                        start_index=start,
                        missing_only=visibility and not rebuild and not prefix,
                    )
                ):
                    continue
                if rebuild:
                    self.reset(self.buffer.items)
                if (visibility or prefix) and not rebuild:
                    pieces = [
                        _Piece(
                            rows,
                            tag,
                            item.entry_index,
                            item.reasoning_layout,
                            item.reasoning_expanded,
                            item.trace_collapsed,
                        )
                        for item in rendered
                        for rows, tag in item.pieces
                    ]
                    if prefix:
                        pieces.extend(
                            piece for piece in self.buffer.pieces if piece.entry_index >= stop
                        )
                    else:
                        changed = {item.entry_index for item in rendered}
                        pieces.extend(
                            piece
                            for piece in self.buffer.pieces
                            if piece.entry_index not in changed
                        )
                        pieces.sort(key=lambda piece: piece.entry_index)
                        self.buffer.rendered_count = stop
                    self.buffer.pieces = pieces
                    self.rebuild()
                else:
                    self.append_rendered_entries(tuple(rendered))
                    self.buffer.rendered_count = stop
                if prefix:
                    self.buffer.prefix_pending = 0
                    delta = self.buffer.entry_line(prefix)
                    self.owner.post_message(self.prefix_rendered(delta, self.buffer.revision))
                self.buffer.render_width = width
                self.render_theme = theme_for(self.owner)
                self.buffer.full_render_pending = False
                self.buffer.visibility_pending = False
                for entry in rendered:
                    self.buffer.prepared_reasoning.pop(entry.entry_index, None)
                self.owner.refresh(layout=True)
                if stop < len(self.buffer.items):
                    await self.owner.wait_for_refresh()
        finally:
            self.render_active = False
            self.render_idle.set()

    def reset(self, entries: list[TranscriptEntry]) -> bool:
        """Reset prepared rows for a full replacement; True when width is known."""
        self.render_failed = False
        self.pending_history_state = None
        self.buffer.reset(entries)
        self.cache.clear()
        self.owner.display = bool(entries)
        self.owner.virtual_size = Size(0, 0)
        return self.size_known and self.owner.scrollable_content_region.width > 0

    def render_entries(self) -> None:
        if self.render_failed:
            return
        width = self.owner.scrollable_content_region.width
        if width <= 0 or not self.size_known:
            return
        if self.requires_background_render(tuple(self.buffer.items)):
            self.schedule()
            return
        self.reset(self.buffer.items)
        self.write_entries(0, len(self.buffer.items))
        self.buffer.render_width = width
        self.render_theme = theme_for(self.owner)
        self.buffer.rendered_count = len(self.buffer.items)

    def write_entry(
        self,
        entry: TranscriptEntry,
        *,
        entry_index: int,
    ) -> None:
        self.buffer.add_pieces(self.render_one(entry, entry_index=entry_index))

    def append_rendered_entries(self, entries: tuple[_RenderedEntry, ...]) -> None:
        for entry in entries:
            self.buffer.add_pieces(entry)
        self.sync_virtual_size()

    def rerender_entry(self, entry_index: int) -> bool:
        piece_indexes = self.buffer.piece_indexes_by_entry.get(entry_index)
        if not piece_indexes:
            return self.buffer.trace_entry_hidden(entry_index)
        entry = self.buffer.items[entry_index]
        if (
            entry.reasoning
            and self.buffer.visibility_pending
            and self.buffer.entry_needs_render(entry_index)
        ):
            return False
        rendered = self.render_one(
            entry,
            entry_index=entry_index,
        )
        if len(rendered.pieces) != len(piece_indexes):
            return False
        resized = self.buffer.patch(rendered, piece_indexes)
        self.owner.virtual_size = Size(self.buffer.widest_line_width, len(self.buffer.lines))
        self.cache.clear()
        self.owner.refresh(layout=resized)
        return True

    def render_one(
        self,
        entry: TranscriptEntry,
        *,
        entry_index: int,
    ) -> _RenderedEntry:
        requests = self.render_requests(
            (entry,),
            start_index=entry_index,
            visible_only=False,
        )
        console = self.owner.app.console
        return _render_entry_requests(
            requests,
            render_tool=self.render_tool,
            console=console,
            render_contexts={},
            options=console.options.update_width(
                max(self.owner.scrollable_content_region.width, 1)
            ),
        )[0]

    def render_requests(
        self,
        entries: tuple[TranscriptEntry, ...],
        *,
        start_index: int,
        missing_only: bool = False,
        visible_only: bool = True,
    ) -> tuple[_EntryRenderRequest, ...]:
        theme = theme_for(self.owner)
        requests: list[_EntryRenderRequest] = []
        for offset, entry in enumerate(entries):
            entry_index = start_index + offset
            if (visible_only and self.buffer.trace_entry_hidden(entry_index)) or (
                missing_only and not self.buffer.entry_needs_render(entry_index)
            ):
                continue
            requests.append(
                _EntryRenderRequest(
                    entry=entry,
                    entry_index=entry_index,
                    theme=theme,
                    reasoning_expanded=self.buffer.reasoning_expanded_by_entry.get(
                        entry_index,
                        self.buffer.reasoning_expanded,
                    ),
                    reasoning_layout=self.buffer.prepared_reasoning.get(entry_index)
                    or next(
                        (
                            self.buffer.pieces[index].reasoning_layout
                            for index in self.buffer.piece_indexes_by_entry.get(entry_index, ())
                            if self.buffer.pieces[index].tag == "reasoning"
                        ),
                        None,
                    ),
                    highlighted=self.hovered_entry == entry_index,
                    trace_collapsed=(
                        self.buffer.is_trace_collapsed(entry.run_id)
                        if entry.kind == "run" and entry.run_id in self.buffer.trace_summary_indexes
                        else None
                    ),
                )
            )
        return tuple(requests)

    def sync_virtual_size(self) -> None:
        """Publish one size change after a complete entry or load chunk."""

        if self.buffer.trace_visibility_dirty:
            self.rebuild()
            return
        margin = int(self.buffer.last_visible_kind in _INPUT_MESSAGE_KINDS)
        if self.owner.styles.margin.bottom != margin:
            self.owner.styles.margin = (0, 0, margin, 0)
        self.owner.virtual_size = Size(self.buffer.widest_line_width, len(self.buffer.lines))

    def rebuild(self) -> None:
        self.buffer.rebuild_lines()
        self.cache.clear()
        self.sync_virtual_size()
        self.owner.refresh(layout=True)
