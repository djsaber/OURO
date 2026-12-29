from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Literal

import pytest
from rich.cells import cell_len
from rich.console import Console
from textual.app import App, ComposeResult

from ouro.kernel.message import MessageRecord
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
from ouro.tui.workspace.conversation.transcript import tool_outcome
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


@pytest.mark.parametrize("name", ["Glob", "Grep"])
def test_search_presentation_omits_missing_arguments(name: str) -> None:
    assert not present_tool(_tool(name, status="failed")).lines


@pytest.mark.parametrize(
    ("name", "argument", "first_line", "suffix"),
    [
        ("PowerShell", "command", "Get-ChildItem", ""),
        ("RunCode", "code", 'r = call("GetGoal")', " • 3 lines"),
    ],
)
def test_script_presentation_keeps_full_preview_for_layout_time(
    name: str, argument: str, first_line: str, suffix: str
) -> None:
    tool = _tool(name, arguments={argument: first_line + "\r\n\r\n    " + "x" * 180})
    presentation = present_tool(tool)

    assert len(presentation.lines) == 1
    assert presentation.lines[0].text == first_line + " ↵ " + "x" * 180 + suffix

    rendered = _tool_activity_text(tool, frame=0, theme=DEFAULT_TUI_THEME)
    for width in (40, 240):
        lines = Console(width=width, color_system=None).render_lines(rendered, pad=False)
        assert len(lines) == 2
        detail = "".join(segment.text for segment in lines[1])
        assert detail.endswith("…" if width == 40 else "x" * 180 + suffix)


@pytest.mark.parametrize("status", ["completed", "failed"])
def test_run_code_keeps_duration_next_to_name_and_line_count_with_code(
    status: RuntimeToolCallStatus,
) -> None:
    code = 'r = call("Read", path="文档.md")\n\nif not r["is_error"]:\n    return r["content"]\n'
    start = datetime(2026, 12, 18, tzinfo=UTC)
    block = {
        "type": "tool_result",
        "status": status,
        "started_at": start.isoformat(),
        "result": {"ended_at": (start + timedelta(milliseconds=750)).isoformat()},
    }
    tool = tool_outcome(
        _tool("RunCode", arguments={"code": code}, status="ready"),
        block,
        MessageRecord("tool_result", [block], created_at=start + timedelta(seconds=2)),
    )
    header, detail = _tool_activity_text(tool, frame=0, theme=DEFAULT_TUI_THEME).plain.splitlines()
    assert "RunCode" in header and "750ms" in header
    assert "4 lines" in detail
    assert all(line.strip() in detail for line in code.splitlines() if line.strip())


@pytest.mark.parametrize("arguments", [{}, {"code": " \r\n\t"}, {"code": 42}])
def test_run_code_omits_invalid_source(arguments: dict[str, object]) -> None:
    tool = _tool("RunCode", arguments=arguments, status="failed")
    assert _tool_activity_text(tool, frame=0, theme=DEFAULT_TUI_THEME).plain == "RunCode"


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
        assert cell_len(row.render_line(0).text) <= 10


class _HistoryApp(App[None]):
    def __init__(self) -> None:
        super().__init__()
        self.history = ConversationHistory(_tool_activity_text)

    def compose(self) -> ComposeResult:
        yield self.history


@pytest.mark.asyncio
async def test_subagent_status_changes_preserve_surrounding_history() -> None:
    app = _HistoryApp()
    tool = _tool("SpawnAgent", status="waiting_child")

    async with app.run_test(size=(100, 30)):
        app.history.append(TranscriptEntry(kind="assistant", text="Unrelated history."))
        app.history.append(TranscriptEntry(kind="tool", run_id="run_root", tool=tool))
        app.history.append(TranscriptEntry(kind="assistant", text="Later history."))
        await app.history.wait_until_rendered()

        first = RuntimeActivitySnapshot(
            session_id="ses_child",
            run_id="run_child",
            status="running",
            activity="streaming_text",
        )
        app.history.update_agents((_agent(first),))

        assert "Unrelated history." in app.history.rendered_text
        assert "Later history." in app.history.rendered_text
        assert "Responding" in app.history.rendered_text
        assert "Inspect the event pipeline" in app.history.rendered_text

        second = replace(first, activity="streaming_reasoning")
        app.history.update_agents((_agent(second),))

        assert "Unrelated history." in app.history.rendered_text
        assert "Later history." in app.history.rendered_text
        assert "Thinking" in app.history.rendered_text
        assert "Responding" not in app.history.rendered_text
        assert "Inspect the event pipeline" in app.history.rendered_text
