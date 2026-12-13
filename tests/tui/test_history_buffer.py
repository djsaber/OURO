"""Check transcript geometry and disclosure state without mounting a widget."""

import subprocess
import sys
from dataclasses import replace

import pytest

from ouro.tui.runtime.models import RuntimeToolCallActivity
from ouro.tui.runtime.status import RunPresentation
from ouro.tui.workspace.conversation.buffer import HistoryBuffer
from ouro.tui.workspace.conversation.history_models import (
    PreparedLine,
    TranscriptEntry,
    _RenderedEntry,
)


def test_buffer_does_not_load_textual():
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, ouro.tui.workspace.conversation.buffer\n"
            "assert 'textual' not in sys.modules",
        ],
        check=True,
    )


def test_piece_height_moves_the_next_user_turn_without_losing_row_identity():
    history = HistoryBuffer()
    history.register_entry(TranscriptEntry(kind="assistant", text="start"))
    history.register_entry(TranscriptEntry(kind="user", text="next"))
    row = PreparedLine.blank(80)
    history.add_pieces(_RenderedEntry(0, (([row] * 2, "body"),)))
    history.add_pieces(_RenderedEntry(1, (([row], "user"),)))
    assert history.height_before(1) == (2, 1)
    assert history.entry_at_row(2) == 1
    indexes = history.piece_indexes_by_entry[0]
    assert not history.patch(_RenderedEntry(0, (([row] * 2, "body"),)), indexes)
    assert history.patch(_RenderedEntry(0, (([row] * 5, "body"),)), indexes)
    assert history.user_lines == [5]
    assert history.entry_line(1) == 5
    assert [history.entry_at_row(i) for i in (0, 4, 5)] == [0, 0, 1]
    assert history.height_before(6) == (6, 2)
    with pytest.raises(IndexError):
        history.entry_at_row(6)


def test_prepend_preserves_reasoning_and_tool_identity_across_batches():
    history = HistoryBuffer()
    call = RuntimeToolCallActivity(
        id="id", name="Read", status="streaming", index=0, batch_id="first"
    )
    other = replace(call, batch_id="second")
    history.register_entry(TranscriptEntry(kind="tool", run_id="r", tool=call))
    history.register_entry(TranscriptEntry(kind="tool", run_id="r", tool=other))
    history.register_entry(TranscriptEntry(kind="assistant", reasoning="why"))
    assert history.toggle_reasoning(2)
    assert not history.toggle_reasoning(0)
    assert not history.is_reasoning_expanded(2)
    history.prepend((TranscriptEntry(kind="user", text="older"),))
    assert history.is_reasoning_expanded(2)
    assert not history.is_reasoning_expanded(3)
    update = replace(other, argument_stream_tail="part")
    assert history.update_tools([update], run_id="r") == ({"id"}, [2])
    assert history.tool_activity("r", "first", "id") is call
    assert history.tool_activity("r", "second", "id") is update
    assert history.update_tools([update], run_id="r") == ({"id"}, [])
    assert history.update_tools([update], run_id="elsewhere") == (set(), [])
    history.reset([])
    assert history.tool_activity("r", "second", "id") is None


def test_closed_run_hides_only_intermediate_steps_and_retains_final_reasoning():
    history = HistoryBuffer()
    history.register_entry(TranscriptEntry(kind="tool", run_id="r"))
    history.register_entry(TranscriptEntry(kind="assistant", run_id="r", reasoning="why"))
    history.register_entry(TranscriptEntry(kind="assistant", run_id="r", text="answer"))
    run = RunPresentation("r", "completed", "model", 1.0)
    history.register_entry(TranscriptEntry(kind="run", run_id="r", run=run))
    assert history.presented_run_ids == {"r"}
    assert history.trace_visibility_dirty
    for i in range(4):
        history.add_pieces(_RenderedEntry(i, (([PreparedLine.blank(8)], "body"),)))
    history.rebuild_lines()
    assert history.entry_at_row(0) == 1
    assert history.trace_entry_hidden(0)
    assert not history.trace_visibility_dirty
    assert not history.toggle_trace(2)
    assert history.toggle_trace(3)
    history.rebuild_lines()
    assert history.entry_at_row(0) == 0
    assert history.entry_line(3) > history.entry_line(2)
    assert history.toggle_trace(3)
    history.rebuild_lines()
    assert history.entry_at_row(0) == 1
