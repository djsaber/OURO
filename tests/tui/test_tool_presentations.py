from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Literal

import pytest
from rich.cells import cell_len
from rich.console import Console
from textual.app import App, ComposeResult

from ouro.tui.runtime.models import (
    AgentTreeNode,
    RuntimeActivitySnapshot,
    RuntimeToolCallActivity,
    RuntimeToolCallStatus,
)
from ouro.tui.terminal.presentation import present_tool
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.history_models import TranscriptEntry
from ouro.tui.workspace.conversation.tools import ToolActivityRow, _tool_activity_text
from tests.tui.helpers import resize_terminal


def _tool(
    name: str,
    *,
    arguments: dict[str, object] | None = None,
    result: dict[str, object] | None = None,
    status: RuntimeToolCallStatus = "completed",
) -> RuntimeToolCallActivity:
    return RuntimeToolCallActivity(
        id="call_1",
        name=name,
        status=status,
        index=0,
        arguments=arguments or {},
        result_data=result or {},
    )


def _agent(
    activity: RuntimeActivitySnapshot,
    *,
    nickname: str | None = "Scout",
    execution_mode: Literal["sync", "async"] = "async",
) -> AgentTreeNode:
    return AgentTreeNode(
        revision=1,
        delegation_id="dlg_1",
        root_session_id="ses_root",
        session_id="ses_child",
        parent_session_id="ses_root",
        parent_run_id="run_root",
        parent_tool_call_id="call_1",
        agent_id="general",
        agent_name="General Agent",
        nickname=nickname,
        task_description="Inspect the event pipeline",
        status="running",
        execution_mode=execution_mode,
        control_state="open",
        activity=activity,
    )


@pytest.mark.parametrize(
    "result,expected",
    [({}, "screens/ui.png"), ({"width": 2048, "height": 1024}, "screens/ui.png • 2048 x 1024")],
)
def test_image_tool_presentation_shows_path_and_loaded_resolution(result, expected):
    presentation = present_tool(
        _tool("ViewImage", arguments={"path": "screens/ui.png"}, result=result)
    )
    assert [line.text for line in presentation.lines] == [expected]


def test_file_tool_presentations_expose_target_and_line_semantics() -> None:
    read = present_tool(
        _tool(
            "Read",
            arguments={"path": "src/app.py", "offset": 120},
            result={"line_count": 51},
        )
    )
    write = present_tool(
        _tool(
            "Write",
            arguments={"path": "src/new.py", "content": "one\ntwo\n", "mode": "append"},
        )
    )
    edit = present_tool(
        _tool(
            "Edit",
            arguments={
                "path": "src/edit.py",
                "old": "old one\nold two",
                "new": "new one\nnew two\nnew three",
            },
        )
    )

    assert all(value in read.lines[0].text for value in ("src/app.py", "120 - 170 lines"))
    assert all(value in write.lines[0].text for value in ("src/new.py", "+2 lines", "append"))
    assert all(value in edit.lines[0].text for value in ("src/edit.py", "+3", "−2"))


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        ("Glob", {"pattern": "**/*.py", "path": "src"}, "**/*.py • src"),
        ("Glob", {"pattern": "*.py", "path": None}, "*.py"),
        ("Grep", {"pattern": r"foo\s+bar"}, r"foo\s+bar"),
        (
            "Grep",
            {"pattern": "TODO|FIXME", "path": "src", "glob": "*.py", "type": "py"},
            "TODO|FIXME • src • glob: *.py • type: py",
        ),
        ("Grep", {"pattern": "  needle  ", "glob": None, "type": None}, "  needle  "),
    ],
)
def test_search_presentation_shows_pattern_and_explicit_scope(
    name: str,
    arguments: dict[str, object],
    expected: str,
) -> None:
    presentation = present_tool(_tool(name, arguments=arguments))

    assert [line.text for line in presentation.lines] == [expected]


@pytest.mark.parametrize("name", ["Glob", "Grep"])
def test_search_presentation_omits_missing_arguments(name: str) -> None:
    assert not present_tool(_tool(name, status="failed")).lines


@pytest.mark.parametrize("name", ["Glob", "Grep"])
@pytest.mark.parametrize("status", ["running", "completed", "failed"])
def test_search_detail_stays_on_one_line_and_uses_available_width(
    name: str, status: RuntimeToolCallStatus
) -> None:
    theme = replace(DEFAULT_TUI_THEME, inline_separator_mark="|")
    tool = _tool(
        name,
        arguments={"pattern": "first\r\nsecond" + "x" * 80, "path": "src"},
        status=status,
    )
    rendered = _tool_activity_text(tool, frame=0, theme=theme)

    assert rendered.plain.splitlines()[1].endswith("first ↵ second" + "x" * 80 + " | src")
    for width in (40, 120):
        console = Console(width=width, color_system=None)
        lines = [
            "".join(segment.text for segment in line)
            for line in console.render_lines(rendered, pad=False)
        ]
        assert len(lines) == 2
        assert all(cell_len(line) <= width for line in lines)
        assert lines[1].endswith("…" if width == 40 else " | src")


def test_command_presentation_keeps_full_flattened_command_for_layout_time() -> None:
    command = "Get-ChildItem\n" + "x" * 180
    presentation = present_tool(_tool("PowerShell", arguments={"command": command}))

    assert len(presentation.lines) == 1
    assert presentation.lines[0].text == "Get-ChildItem ↵ " + "x" * 180

    rendered = _tool_activity_text(
        _tool("PowerShell", arguments={"command": command}),
        frame=0,
        theme=DEFAULT_TUI_THEME,
    )
    assert rendered.no_wrap is True
    assert rendered.overflow == "ellipsis"


def test_todolist_presentation_exposes_progress_and_item_states() -> None:
    tool = _tool(
        "TodoList",
        arguments={
            "todos": [
                {"title": "Inspect architecture", "status": "done"},
                {"title": "Implement lifecycle", "status": "in_progress"},
                {"title": "Run tests", "status": "pending"},
            ]
        },
    )
    presentation = present_tool(tool)

    assert presentation.summary == "1/3 done"
    assert [line.state for line in presentation.lines] == ["done", "active", "pending"]
    assert [line.text for line in presentation.lines] == [
        "Inspect architecture",
        "Implement lifecycle",
        "Run tests",
    ]

    empty = present_tool(_tool("TodoList", arguments={"todos": []}))
    assert empty.summary == "empty"
    assert not empty.lines
    missing = present_tool(_tool("TodoList", arguments={}))
    assert missing.summary is None
    assert not missing.lines


def test_spawn_agent_uses_agent_identity_and_places_task_below_header() -> None:
    tool = _tool(
        "SpawnAgent",
        arguments={
            "agent_id": "general",
            "nickname": "Fallback nickname",
            "description": "Fallback description",
        },
        status="waiting_child",
    )
    activity = RuntimeActivitySnapshot(
        session_id="ses_child",
        run_id="run_child",
        status="running",
        activity="streaming_text",
    )
    presentation = present_tool(tool)

    assert presentation.title == "Fallback nickname"
    assert (
        "SpawnAgent"
        not in _tool_activity_text(
            tool,
            frame=0,
            theme=DEFAULT_TUI_THEME,
        ).plain
    )

    rendered_text = _tool_activity_text(
        tool,
        frame=0,
        theme=DEFAULT_TUI_THEME,
        agent=_agent(activity),
    )
    rendered = rendered_text.plain

    assert "SpawnAgent" not in rendered
    header, detail = rendered.splitlines()
    assert all(value in header for value in ("General Agent", "Scout", "background"))
    assert "Responding" in detail and "Inspect the event pipeline" in detail


@pytest.mark.parametrize(
    ("execution_mode", "expected_status"),
    (("sync", "working"), ("async", "background")),
)
def test_spawn_agent_first_frame_uses_request_for_complete_preview(
    execution_mode: Literal["sync", "async"],
    expected_status: str,
) -> None:
    tool = _tool(
        "SpawnAgent",
        arguments={
            "agent_id": "general",
            "description": "Inspect the event pipeline",
            "execution_mode": execution_mode,
        },
        status="waiting_child",
    )

    initial = _tool_activity_text(
        tool,
        frame=0,
        theme=DEFAULT_TUI_THEME,
    ).plain.splitlines()
    updated = _tool_activity_text(
        tool,
        frame=0,
        theme=DEFAULT_TUI_THEME,
        agent=_agent(
            RuntimeActivitySnapshot(
                session_id="ses_child",
                run_id="run_child",
                status="queued",
                activity="queued",
            ),
            nickname=None,
            execution_mode=execution_mode,
        ),
    ).plain.splitlines()

    for (header, detail), name in ((initial, "general"), (updated, "General Agent")):
        assert name in header and expected_status in header
        assert "Dispatching" in detail and "Inspect the event pipeline" in detail


def test_streaming_tool_fills_argument_window_without_execution_details() -> None:
    preview = 'prefix:{"content":"实时参数流"}'
    tool = replace(
        _tool(
            "Write",
            arguments={"path": "should-not-render.txt", "content": "hidden"},
            status="streaming",
        ),
        argument_stream_tail=preview,
    )

    rendered_text = _tool_activity_text(
        tool,
        frame=9,
        theme=DEFAULT_TUI_THEME,
    )
    rendered = rendered_text.plain
    assert "Write" in rendered and rendered.rstrip().endswith(preview)
    assert "should-not-render.txt" not in rendered
    assert "\n" not in rendered


@pytest.mark.asyncio
async def test_streaming_tool_keeps_latest_arguments_on_one_line_across_resizes() -> None:
    tool = replace(
        _tool("Write", status="streaming"),
        argument_stream_tail="x" * 150 + "最新\r\n\t参数",
    )
    app = App[None]()
    app.tui_theme = replace(DEFAULT_TUI_THEME, spinner_frames=("*",))
    async with app.run_test() as pilot:
        row = ToolActivityRow(tool, run_id=None)
        row.styles.margin = (0, 2)
        await app.mount(row)
        for width in (120, 36, 100):
            await resize_terminal(pilot, width, 8)
            assert row.size.height == 1
            line = row.render_line(0).text.rstrip()
            assert "Write" in line
            assert line.endswith("最新   参数")
            assert cell_len(line) == row.size.width

        await resize_terminal(pilot, 10, 8)
        assert row.size.height == 1
        assert row.render_line(0).text == "* Wri…"


@pytest.mark.parametrize("tool_name", ["Read", "SpawnAgent"])
@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(304.2, "5m 04.2s"), (3_904.2, "1h 5m 04.2s"), (93_784.5, "1d 2h 3m 04.5s")],
)
def test_tool_elapsed_time_omits_zero_and_uses_shared_duration_format(
    tool_name: str, seconds: float, expected: str
) -> None:
    started_at = datetime(2026, 8, 28, tzinfo=UTC)
    zero = replace(_tool("Read"), started_at=started_at, ended_at=started_at)
    submillisecond = replace(
        _tool("Read"), started_at=started_at, ended_at=started_at + timedelta(microseconds=1)
    )
    elapsed = replace(
        _tool(tool_name), started_at=started_at, ended_at=started_at + timedelta(seconds=seconds)
    )

    zero_text = _tool_activity_text(
        zero,
        frame=0,
        theme=DEFAULT_TUI_THEME,
    ).plain
    submillisecond_text = _tool_activity_text(
        submillisecond,
        frame=0,
        theme=DEFAULT_TUI_THEME,
    ).plain
    elapsed_rendered = _tool_activity_text(
        elapsed,
        frame=0,
        theme=DEFAULT_TUI_THEME,
    )
    elapsed_text = elapsed_rendered.plain

    assert "0s" not in zero_text
    assert "0ms" not in submillisecond_text
    assert expected in elapsed_text


def test_spawn_agent_uses_existing_child_tool_activity_status() -> None:
    activity = RuntimeActivitySnapshot(
        session_id="ses_child",
        run_id="run_child",
        status="running",
        activity="executing_tools",
    )

    rendered = _tool_activity_text(
        _tool("SpawnAgent", status="waiting_child"),
        frame=0,
        theme=DEFAULT_TUI_THEME,
        agent=_agent(activity, nickname=None),
    ).plain

    header, detail = rendered.splitlines()
    assert "General Agent" in header and "Inspect the event pipeline" not in header
    assert "Running tools" in detail and "Inspect the event pipeline" in detail


def test_spawn_agent_uses_dispatching_as_its_initial_detail_status() -> None:
    activity = RuntimeActivitySnapshot(
        session_id="ses_child",
        run_id="run_child",
        status="queued",
        activity="queued",
    )
    agent = replace(_agent(activity), status="queued", activity=None)

    rendered = _tool_activity_text(
        _tool("SpawnAgent", status="waiting_child"),
        frame=0,
        theme=DEFAULT_TUI_THEME,
        agent=agent,
    ).plain

    header, detail = rendered.splitlines()
    assert all(value in header for value in ("General Agent", "Scout", "background"))
    assert "Dispatching" in detail and "Inspect the event pipeline" in detail


def test_spawn_agent_distinguishes_foreground_work_from_background_work() -> None:
    activity = RuntimeActivitySnapshot(
        session_id="ses_child",
        run_id="run_child",
        status="running",
        activity="streaming_text",
    )

    rendered = _tool_activity_text(
        _tool("SpawnAgent", status="waiting_child"),
        frame=0,
        theme=DEFAULT_TUI_THEME,
        agent=_agent(activity, execution_mode="sync"),
    ).plain

    header = rendered.splitlines()[0]
    assert "working" in header and "background" not in header


@pytest.mark.parametrize(
    ("agent_status", "expected"),
    (("completed", "done"), ("failed", "failed"), ("aborted", "failed")),
)
def test_spawn_agent_uses_task_outcome_status(
    agent_status: str,
    expected: str,
) -> None:
    activity = RuntimeActivitySnapshot(
        session_id="ses_child",
        run_id="run_child",
        status="idle",
        activity="idle",
    )
    agent = replace(_agent(activity), status=agent_status, activity=None)

    rendered_text = _tool_activity_text(
        _tool("SpawnAgent", status="completed"),
        frame=0,
        theme=DEFAULT_TUI_THEME,
        agent=agent,
    )
    rendered = rendered_text.plain
    header, detail = rendered.splitlines()

    assert all(value in header for value in ("General Agent", "Scout", expected))
    assert expected.title() in detail and "Inspect the event pipeline" in detail


class _HistoryApp(App[None]):
    def __init__(self) -> None:
        super().__init__()
        self.history = ConversationHistory(_tool_activity_text)

    def compose(self) -> ComposeResult:
        yield self.history


@pytest.mark.asyncio
async def test_subagent_status_replaces_only_its_indexed_history_piece() -> None:
    app = _HistoryApp()
    tool = _tool("SpawnAgent", status="waiting_child")

    async with app.run_test(size=(100, 30)):
        app.history.append(TranscriptEntry(kind="assistant", text="Unrelated history."))
        app.history.append(TranscriptEntry(kind="tool", run_id="run_root", tool=tool))
        app.history.append(TranscriptEntry(kind="assistant", text="Later history."))
        await app.history.wait_until_rendered()
        line_buffer = app.history.buffer.lines
        unaffected_line = line_buffer[0]

        first = RuntimeActivitySnapshot(
            session_id="ses_child",
            run_id="run_child",
            status="running",
            activity="streaming_text",
        )
        app.history.update_agents((_agent(first),))

        assert app.history.buffer.lines is line_buffer
        assert app.history.buffer.lines[0] is unaffected_line
        assert "Responding" in app.history.rendered_text
        assert "Inspect the event pipeline" in app.history.rendered_text

        second = replace(first, activity="streaming_reasoning")
        app.history.update_agents((_agent(second),))

        assert app.history.buffer.lines is line_buffer
        assert app.history.buffer.lines[0] is unaffected_line
        assert "Thinking" in app.history.rendered_text
        assert "Responding" not in app.history.rendered_text
        assert "Inspect the event pipeline" in app.history.rendered_text
