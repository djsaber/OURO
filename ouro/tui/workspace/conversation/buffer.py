"""Track logical entries, visibility, and prepared line offsets independently of the viewport."""

from bisect import bisect_left, bisect_right
from collections.abc import Iterable
from dataclasses import replace

from ouro.tui.runtime.models import AgentTreeNode, RuntimeToolCallActivity
from ouro.tui.terminal.theme import TuiTheme
from ouro.tui.workspace.conversation.history_models import (
    _FRAMED_MESSAGE_KINDS,
    _INPUT_MESSAGE_KINDS,
    PreparedLine,
    ReasoningLayout,
    TranscriptEntry,
    TranscriptEntryKind,
    _Piece,
    _RenderedEntry,
)


class HistoryBuffer:
    def __init__(self, *, reasoning_expanded: bool = True, collapse_traces: bool = True) -> None:
        self.lines: list[PreparedLine] = []
        self.last_visible_kind: TranscriptEntryKind | None = None
        self.widest_line_width = 0
        self.items: list[TranscriptEntry] = []
        self.pieces: list[_Piece] = []
        self.piece_line_starts: list[int] = []
        self.piece_indexes_by_entry: dict[int, list[int]] = {}
        self.tool_entry_indexes: dict[tuple[str | None, str | None, str], int] = {}
        self.user_lines: list[int] = []
        self.render_width = 0
        self.render_theme: TuiTheme | None = None
        self.reasoning_expanded = reasoning_expanded
        self.reasoning_expanded_by_entry: dict[int, bool] = {}
        self.collapse_traces = collapse_traces
        self.trace_collapsed_by_run: dict[str, bool] = {}
        self.trace_run_by_entry: dict[int, str] = {}
        self.trace_summary_indexes: dict[str, int] = {}
        self.run_entry_indexes: dict[str, int] = {}
        self.open_trace_entries: dict[str, list[int]] = {}
        self.visibility_pending = False
        self.prepared_reasoning: dict[int, ReasoningLayout] = {}
        self.trace_visibility_dirty = False
        self.rendered_count = 0
        self.prefix_pending = 0
        self.revision = 0
        self.full_render_pending = False

    @property
    def last_entry_kind(self) -> TranscriptEntryKind | None:
        return self.items[-1].kind if self.items else None

    @property
    def user_entries(self) -> tuple[TranscriptEntry, ...]:
        return tuple(entry for entry in self.items if entry.kind == "user")

    @property
    def user_turns(self) -> tuple[str, ...]:
        return tuple(entry.text for entry in self.user_entries)

    @property
    def run_lines(self) -> tuple[int, ...]:
        """Locate each Run at its first visible history piece."""
        seen: set[str] = set()
        lines: list[int] = []
        for piece, line in zip(self.pieces, self.piece_line_starts, strict=True):
            run_id = self.items[piece.entry_index].run_id
            if run_id is None or run_id in seen or self.trace_entry_hidden(piece.entry_index):
                continue
            seen.add(run_id)
            lines.append(line)
        return tuple(lines)

    def entry_at_row(self, row: int) -> int:
        if not 0 <= row < len(self.lines):
            raise IndexError(row)
        return self.pieces[bisect_right(self.piece_line_starts, row) - 1].entry_index

    @staticmethod
    def same_entry_boundary(
        cached: TranscriptEntry,
        current: TranscriptEntry,
    ) -> bool:
        """Compare immutable position identity, excluding mutable projections."""

        if cached.kind != current.kind:
            return False
        if cached.kind == "tool":
            return (
                cached.run_id == current.run_id
                and cached.tool is not None
                and current.tool is not None
                and cached.tool.id == current.tool.id
                and cached.tool.batch_id == current.tool.batch_id
            )
        if cached.kind == "run":
            return cached.run_id == current.run_id
        return cached == current

    def merge_entries(self, entries: list[TranscriptEntry]) -> list[int]:
        """Adopt canonical entries and return the summaries that need repainting."""
        if self.items == entries:
            # Visual equality excludes message IDs, source positions and edit eligibility.
            self.items = entries
            return []

        shared = 0
        changed = []
        for index, (cached, current) in enumerate(zip(self.items, entries, strict=False)):
            if index >= self.rendered_count or not self.same_entry_boundary(cached, current):
                break
            shared += 1
            if current.kind == "tool" and current.agent is None and cached.agent is not None:
                current = entries[index] = replace(current, agent=cached.agent)
            if current.kind in {"tool", "run"} and current != cached:
                changed.append(index)

        truncated = shared < len(self.items)
        if truncated:
            self.pieces = [piece for piece in self.pieces if piece.entry_index < shared]
            self.reasoning_expanded_by_entry = {
                index: expanded
                for index, expanded in self.reasoning_expanded_by_entry.items()
                if index < shared
            }
        self.items = entries
        self.rendered_count = shared
        self.refresh_traces()
        self.index_tools()
        if self.trace_visibility_dirty:
            self.visibility_pending = True
        if truncated or self.trace_visibility_dirty:
            self.rebuild_lines()
        return changed

    def register_entry(
        self,
        entry: TranscriptEntry,
        *,
        reasoning_expanded: bool | None = None,
    ) -> int:
        entry_index = len(self.items)
        self.items.append(entry)
        self.track_trace_entry(entry_index, entry)
        if entry.tool is not None:
            self.tool_entry_indexes[(entry.run_id, entry.tool.batch_id, entry.tool.id)] = (
                entry_index
            )
        if (
            entry.reasoning
            and reasoning_expanded is not None
            and reasoning_expanded != self.reasoning_expanded
        ):
            self.reasoning_expanded_by_entry[entry_index] = reasoning_expanded
        return entry_index

    def tool_activity(
        self,
        run_id: str | None,
        batch_id: str | None,
        tool_call_id: str,
    ) -> RuntimeToolCallActivity | None:
        index = self.tool_entry_indexes.get((run_id, batch_id, tool_call_id))
        return self.items[index].tool if index is not None else None

    @property
    def presented_run_ids(self) -> frozenset[str]:
        return frozenset(self.run_entry_indexes)

    def is_reasoning_expanded(self, entry_index: int) -> bool:
        """Return whether a reasoning entry is currently expanded."""
        return self.reasoning_expanded_by_entry.get(
            entry_index,
            self.reasoning_expanded,
        )

    def entry_needs_render(self, entry_index: int) -> bool:
        indexes = self.piece_indexes_by_entry.get(entry_index)
        entry = self.items[entry_index]
        trace_collapsed = (
            self.is_trace_collapsed(entry.run_id)
            if entry.kind == "run" and entry.run_id in self.trace_summary_indexes
            else None
        )
        return not indexes or any(
            (
                self.pieces[index].tag == "reasoning"
                and self.pieces[index].reasoning_expanded != self.is_reasoning_expanded(entry_index)
            )
            or self.pieces[index].trace_collapsed != trace_collapsed
            for index in indexes
        )

    def place_rows(
        self, lines: list[PreparedLine], kind: TranscriptEntryKind, rows: list[PreparedLine]
    ) -> int:
        """Join visible pieces. Framed messages already supply one row on either side."""
        previous = self.last_visible_kind
        if previous in _INPUT_MESSAGE_KINDS and kind not in _FRAMED_MESSAGE_KINDS:
            lines.append(lines[-1])
        elif previous == "tool" and kind not in {"tool", "run", "command"}:
            lines.append(PreparedLine.blank(rows[0].cell_length))
        start = len(lines)
        lines.extend(rows)
        self.last_visible_kind = kind
        return start

    def rebuild_lines(self) -> None:
        """Rebuild visible line offsets from the prepared rows."""
        self.trace_visibility_dirty = False
        lines: list[PreparedLine] = []
        starts: list[int] = []
        user_lines: list[int] = []
        piece_indexes_by_entry: dict[int, list[int]] = {}
        widest = 0
        self.last_visible_kind = None
        for piece_index, piece in enumerate(self.pieces):
            piece_indexes_by_entry.setdefault(piece.entry_index, []).append(piece_index)
            if self.trace_entry_hidden(piece.entry_index):
                starts.append(len(lines))
                continue
            kind = self.items[piece.entry_index].kind
            start = self.place_rows(lines, kind, piece.rows)
            starts.append(start)
            if piece.tag == "user":
                user_lines.append(start)
            widest = max(widest, piece.rows[0].cell_length)
        self.lines = lines
        self.piece_line_starts = starts
        self.piece_indexes_by_entry = piece_indexes_by_entry
        self.user_lines = user_lines
        self.widest_line_width = widest

    def refresh_traces(self) -> None:
        """Find terminal text suffixes at completed Run boundaries.

        Markdown blocks and thinking in the final response stay together.
        Earlier assistant output and tools form the trace; user/harness/notice
        entries are never swallowed. A tool or thinking-only ending has no reply.
        """
        previous = self.trace_run_by_entry
        self.trace_run_by_entry = {}
        self.trace_summary_indexes = {}
        self.run_entry_indexes = {}
        self.open_trace_entries = {}
        for index, entry in enumerate(self.items):
            self.track_trace_entry(index, entry)
        self.trace_visibility_dirty = previous != self.trace_run_by_entry

    def track_trace_entry(self, index: int, entry: TranscriptEntry) -> None:
        """A terminal Run classifies only its own entries, independent of older history."""
        run_id = entry.run_id
        if run_id is None:
            return
        if entry.kind == "run":
            self.run_entry_indexes[run_id] = index
        if entry.kind in {"assistant", "tool"}:
            self.open_trace_entries.setdefault(run_id, []).append(index)
        elif (
            entry.kind == "run" and entry.run is not None and entry.run.duration_seconds is not None
        ):
            indexes = self.open_trace_entries.pop(run_id, [])
            split = len(indexes)
            while split:
                tail = self.items[indexes[split - 1]]
                if tail.kind != "assistant" or not tail.text.strip():
                    break
                split -= 1
                if tail.reasoning:
                    break
            if split < len(indexes) and split:
                preceding = self.items[indexes[split - 1]]
                if preceding.kind == "assistant" and preceding.reasoning:
                    split -= 1
            if 0 < split < len(indexes):
                self.trace_summary_indexes[run_id] = index
                self.trace_run_by_entry.update(
                    (trace_index, run_id) for trace_index in indexes[:split]
                )
                self.trace_visibility_dirty = True

    def is_trace_collapsed(self, run_id: str | None) -> bool:
        return (
            self.trace_collapsed_by_run.get(run_id, self.collapse_traces)
            if run_id is not None
            else False
        )

    def trace_entry_hidden(self, entry_index: int) -> bool:
        run_id = self.trace_run_by_entry.get(entry_index)
        return run_id is not None and self.is_trace_collapsed(run_id)

    def entry_line(self, entry_index: int) -> int:
        if entry_index == len(self.items):
            return len(self.lines)
        indexes = self.piece_indexes_by_entry.get(entry_index)
        if indexes:
            return self.piece_line_starts[indexes[0]]
        index = bisect_left(self.pieces, entry_index, key=lambda piece: piece.entry_index)
        return self.piece_line_starts[index] if index < len(self.pieces) else len(self.lines)

    def height_before(self, above_line: int) -> tuple[int, int]:
        index = bisect_left(self.piece_line_starts, above_line)
        if index == len(self.pieces):
            return len(self.lines), len(self.items)
        return self.piece_line_starts[index], self.pieces[index].entry_index

    def index_tools(self) -> None:
        self.tool_entry_indexes = {
            (entry.run_id, entry.tool.batch_id, entry.tool.id): index
            for index, entry in enumerate(self.items)
            if entry.tool is not None
        }

    def reset(self, entries: list[TranscriptEntry]) -> None:
        self.revision += 1
        self.rendered_count = 0
        self.prefix_pending = 0
        self.full_render_pending = False
        self.items = entries
        self.refresh_traces()
        self.pieces.clear()
        self.prepared_reasoning.clear()
        self.visibility_pending = False
        self.piece_line_starts.clear()
        self.piece_indexes_by_entry.clear()
        self.index_tools()
        self.user_lines = []
        self.widest_line_width = 0
        self.lines.clear()
        self.last_visible_kind = None

    def prepend(self, entries: tuple[TranscriptEntry, ...]) -> set[int]:
        """Extend the prefix and identify summaries whose disclosure controls changed."""
        self.revision += 1
        offset = len(entries)
        self.prepared_reasoning = {
            index + offset: layout for index, layout in self.prepared_reasoning.items()
        }
        previous_traces = set(self.trace_summary_indexes)
        self.items = [*entries, *self.items]
        self.index_tools()
        self.refresh_traces()
        self.reasoning_expanded_by_entry = {
            index + offset: expanded for index, expanded in self.reasoning_expanded_by_entry.items()
        }
        if self.rendered_count:
            self.prefix_pending += offset
            self.rendered_count += offset
        for piece in self.pieces:
            piece.entry_index += offset
        self.rebuild_lines()
        return {
            self.trace_summary_indexes[key]
            for key in self.trace_summary_indexes.keys() - previous_traces
        }

    def add_pieces(self, rendered: _RenderedEntry) -> None:
        self.prepared_reasoning.pop(rendered.entry_index, None)
        for rows, tag in rendered.pieces:
            piece = _Piece(
                rows=rows,
                tag=tag,
                entry_index=rendered.entry_index,
                reasoning_layout=rendered.reasoning_layout,
                reasoning_expanded=rendered.reasoning_expanded,
                trace_collapsed=rendered.trace_collapsed,
            )
            start = len(self.lines)
            if not self.trace_entry_hidden(rendered.entry_index):
                start = self.place_rows(self.lines, self.items[rendered.entry_index].kind, rows)
                self.widest_line_width = max(self.widest_line_width, rows[0].cell_length)
                if tag == "user":
                    self.user_lines.append(start)
            self.piece_line_starts.append(start)
            self.pieces.append(piece)
            self.piece_indexes_by_entry.setdefault(rendered.entry_index, []).append(
                len(self.pieces) - 1
            )

    def patch(self, rendered: _RenderedEntry, piece_indexes: list[int]) -> bool:
        """Replace rows and move later offsets only when a piece changes height."""
        entry_index = rendered.entry_index
        resized = False
        for piece_index, (new_rows, tag) in zip(piece_indexes, rendered.pieces, strict=True):
            piece = self.pieces[piece_index]
            piece.reasoning_layout = rendered.reasoning_layout
            piece.reasoning_expanded = rendered.reasoning_expanded
            piece.trace_collapsed = rendered.trace_collapsed
            old_length = len(piece.rows)
            start = self.piece_line_starts[piece_index]
            if self.trace_entry_hidden(entry_index):
                piece.rows = new_rows
                piece.tag = tag
                continue
            self.lines[start : start + old_length] = new_rows
            delta = len(new_rows) - old_length
            piece.rows = new_rows
            piece.tag = tag
            if delta:
                for later in range(piece_index + 1, len(self.piece_line_starts)):
                    self.piece_line_starts[later] += delta
                old_end = start + old_length
                self.user_lines = [
                    line + delta if line >= old_end else line for line in self.user_lines
                ]
            self.widest_line_width = max(
                self.widest_line_width,
                new_rows[0].cell_length,
            )
            resized |= bool(delta)
        return resized

    def toggle_reasoning(self, entry_index: int) -> bool:
        if not (0 <= entry_index < len(self.items)):
            return False
        entry = self.items[entry_index]
        if not entry.reasoning:
            return False
        expanded = not self.is_reasoning_expanded(entry_index)
        if expanded == self.reasoning_expanded:
            self.reasoning_expanded_by_entry.pop(entry_index, None)
        else:
            self.reasoning_expanded_by_entry[entry_index] = expanded
        return True

    def update_tools(
        self,
        tools: Iterable[RuntimeToolCallActivity],
        *,
        run_id: str | None,
    ) -> tuple[frozenset[str], list[int]]:
        matched: set[str] = set()
        changed_indexes: list[int] = []
        for tool in tools:
            tool_call_id = tool.id
            index = self.tool_entry_indexes.get((run_id, tool.batch_id, tool_call_id))
            if index is None:
                continue
            entry = self.items[index]
            matched.add(tool.id)
            if entry.tool != tool:
                self.items[index] = replace(entry, tool=tool)
                changed_indexes.append(index)
        return frozenset(matched), changed_indexes

    def update_agents(self, agents: Iterable[AgentTreeNode]) -> list[int]:
        changed_indexes: list[int] = []
        for agent in agents:
            if agent.parent_tool_call_id is None:
                continue
            index = self.tool_entry_indexes.get(
                (agent.parent_run_id, agent.parent_batch_id, agent.parent_tool_call_id)
            )
            if index is None:
                continue
            entry = self.items[index]
            if entry.agent == agent:
                continue
            self.items[index] = replace(entry, agent=agent)
            changed_indexes.append(index)

        return changed_indexes

    def toggle_trace(self, entry_index: int) -> bool:
        if not 0 <= entry_index < len(self.items):
            return False
        run_id = self.items[entry_index].run_id
        if run_id is None or self.trace_summary_indexes.get(run_id) != entry_index:
            return False
        self.trace_collapsed_by_run[run_id] = not self.is_trace_collapsed(run_id)
        self.trace_visibility_dirty = True
        return True
