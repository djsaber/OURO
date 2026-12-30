from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import ouro.tui.workspace.conversation.reasoning as tui_reasoning
import ouro.tui.workspace.conversation.tools as tui_widgets_tools
from ouro.kernel.ports.provider import ProviderStreamEvent, ToolCallDelta
from ouro.tui.app import OuroTuiApp
from ouro.tui.ui.widgets import ActivityIndicator
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.turn import AssistantTurn
from ouro.tui.workspace.conversation.view import ConversationView
from tests.tui.helpers import (
    StreamInput,
    run_ready_app,
    visible_label,
    wait_for_history_render,
    wait_for_observed_status,
)
from tests.tui.helpers import wait_until as _wait_until


async def test_completed_reasoning_can_be_collapsed_and_reopened(window_client, tmp_path):
    app = OuroTuiApp(client=await window_client(tmp_path))
    async with run_ready_app(app, size=(100, 32)) as pilot:
        conversation = app.query_one(ConversationView)
        await conversation.set_reasoning_expanded(True)
        await conversation.append_reasoning("Thought 中文 with **literal** syntax. " * 1600)
        await pilot.pause()
        body = app.query_one(AssistantTurn).reasoning._content
        await body.wait_until_rendered()
        await conversation.finish_assistant()
        history = app.query_one(ConversationHistory)
        assert "Thought 中文" in history.rendered_text
        await history.toggle_reasoning(0)
        assert "Thought 中文" not in history.rendered_text
        await history.toggle_reasoning(0)
        assert "Thought 中文" in history.rendered_text


@pytest.mark.asyncio
async def test_streaming_assistant_keeps_completed_lines_while_the_tail_grows(
    window_client, tmp_path: Path
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    async with run_ready_app(app, size=(80, 24)) as pilot:
        conversation = app.query_one(ConversationView)
        await conversation.append_assistant("first")
        await conversation.append_assistant("\n")
        await _wait_until(
            lambda: "first" in conversation.query_one(AssistantTurn).tail.rendered_text,
            pilot,
            description="first completed line rendered",
        )
        await conversation.append_assistant("second")
        await conversation.append_assistant(" grows")
        await pilot.pause()
        turn = conversation.query_one(AssistantTurn)
        assert turn.display
        assert turn.tail.rendered_text == "first\nsecond grows"


async def streaming_window(window_client, home, *, approval_mode="ask"):
    source = StreamInput()
    client = await window_client(home, provider=source)
    session = await client.request(
        "POST",
        "/v1/sessions",
        workspace=str(home),
        approval_mode=approval_mode,
        input={"text": "Begin"},
    )
    sid = session["meta"]["session_id"]
    return OuroTuiApp(client=client, resume_session_id=sid), source.chunks


async def test_tool_call_with_null_argument_delta_keeps_reply_and_status_live(
    window_client, tmp_path: Path
) -> None:
    (tmp_path / "note.txt").write_text("hello", encoding="utf-8")
    app, chunks = await streaming_window(window_client, tmp_path, approval_mode="full_auto")
    async with run_ready_app(app) as pilot:
        indicator = app.query_one(ActivityIndicator)
        chunks.put_nowait(
            ProviderStreamEvent(
                "tool_call_delta",
                tool_call_delta=ToolCallDelta(
                    index=0, id_delta="read", name_delta="Read", arguments_delta=None
                ),
            )
        )
        await _wait_until(
            lambda: "Preparing tool call" in visible_label(indicator),
            pilot,
            description="tool name received before its arguments",
        )
        chunks.put_nowait(
            ProviderStreamEvent(
                "tool_call_delta",
                tool_call_delta=ToolCallDelta(index=0, arguments_delta='{"path":"note.txt"}'),
            )
        )
        chunks.put_nowait(ProviderStreamEvent("done"))
        chunks.put_nowait(ProviderStreamEvent("text_delta", text="The note says hello."))
        chunks.put_nowait(ProviderStreamEvent("done"))

        await wait_for_observed_status(pilot, status="completed")
        await wait_for_history_render(pilot)
        assert "The note says hello." in app.query_one(ConversationHistory).rendered_text
        assert "Ready" in visible_label(indicator)


@pytest.mark.asyncio
async def test_reasoning_stream_renders_markup_syntax_as_plain_text(
    window_client, tmp_path: Path
) -> None:
    app, chunks = await streaming_window(window_client, tmp_path)

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        await app.query_one(ConversationView).set_reasoning_expanded(True)
        fragments = (" [", "data", '-theme="')
        for fragment in fragments:
            chunks.put_nowait(ProviderStreamEvent("reasoning_delta", reasoning_content=fragment))
        await _wait_until(
            lambda: app.state.session.projection.reasoning_text == "".join(fragments),
            pilot,
            description="reasoning fragments delivered",
        )
        expected = "".join(fragments)
        turn = app.query_one(AssistantTurn)
        reasoning = turn.reasoning
        assert reasoning.text == expected
        await _wait_until(
            lambda: reasoning._content.rendered_text.endswith(expected),
            pilot,
            description="literal reasoning content is visible",
        )
        assert "Thinking" in reasoning.label.render_line(0).text


@pytest.mark.asyncio
async def test_reasoning_stream_lines_match_whole_block_rendering(
    window_client, tmp_path: Path
) -> None:
    app, chunks = await streaming_window(window_client, tmp_path)

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        await app.query_one(ConversationView).set_reasoning_expanded(True)
        long_line = " ".join(f"word{number}" for number in range(40))
        text = f'first thought\n\n{long_line}\nmarkup [data-theme=" stays literal\ntrailing partial'
        fragments = tuple(text[index : index + 7] for index in range(0, len(text), 7))

        for fragment in fragments:
            chunks.put_nowait(ProviderStreamEvent("reasoning_delta", reasoning_content=fragment))
        await _wait_until(
            lambda: app.state.session.projection.reasoning_text == "".join(fragments),
            pilot,
            description="reasoning fragments delivered",
        )

        body = app.query_one(AssistantTurn).reasoning._content
        assert body.text == text
        await body.wait_until_rendered()
        console = app.console
        width = body.content_region.width
        options = console.options.update_width(width)
        from ouro.tui.terminal.wrapping import ProseText

        lines = console.render_lines(ProseText(text), options.update_width(width - 2), pad=False)
        whole_block = ["│ " + "".join(segment.text for segment in line).rstrip() for line in lines]
        whole_block = [line.rstrip() for line in whole_block]
        assert body.rendered_text.splitlines() == whole_block
        assert "word39" in body.rendered_text


@pytest.mark.asyncio
async def test_live_surface_resets_round_content_and_reasoning_clock(
    window_client, tmp_path: Path, monkeypatch
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    clock = [100.0]

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(tui_reasoning, "datetime", FixedDateTime)
    monkeypatch.setattr(tui_reasoning, "monotonic", lambda: clock[0])
    app = OuroTuiApp(client=await window_client(tmp_path))
    async with run_ready_app(app) as pilot:
        conversation = app.query_one(ConversationView)
        conversation.begin_model_request(run_id="previous_run")
        await conversation.append_reasoning(
            "Previous thought", started_at=now - timedelta(seconds=30)
        )
        await conversation.append_assistant("Previous answer")
        turn = conversation.query_one(AssistantTurn)
        assert turn.reasoning.duration_seconds is not None
        assert turn.reasoning.duration_seconds >= 30

        await conversation.show_welcome()
        assert not turn.display
        assert not turn.reasoning.text
        assert not turn.tail.text

        conversation.begin_model_request(run_id="next_run")
        await conversation.append_reasoning("Next thought", started_at=now)
        await pilot.pause()
        turn = conversation.query_one(AssistantTurn)
        assert turn.run_id == "next_run"
        assert turn.reasoning.text == "Next thought"
        assert turn.reasoning.duration_seconds is None
        clock[0] += 2
        await conversation.append_assistant("Next answer")
        assert turn.reasoning.duration_seconds == 2
        await conversation.finish_assistant()
        assert not turn.display


@pytest.mark.asyncio
async def test_streaming_tool_preview_becomes_a_single_approval_with_complete_arguments(
    window_client,
    tmp_path: Path,
) -> None:
    app, chunks = await streaming_window(window_client, tmp_path)
    async with run_ready_app(app, size=(100, 32)) as pilot:
        conversation = app.query_one(ConversationView)
        chunks.put_nowait(
            ProviderStreamEvent(
                "tool_call_delta", tool_call_delta=ToolCallDelta(index=0, name_delta="Write")
            )
        )
        await _wait_until(
            lambda: len(conversation.query(".tool-row")) == 1,
            pilot,
            description="streamed tool name",
        )
        row = conversation.query_one(tui_widgets_tools.ToolActivityRow)
        assert row.tool.status == "streaming"
        assert row.tool.argument_stream_tail is None
        assert "Write" in str(row.render())

        chunks.put_nowait(
            ProviderStreamEvent(
                "tool_call_delta",
                tool_call_delta=ToolCallDelta(index=0, arguments_delta='{"path":"out'),
            )
        )
        await _wait_until(
            lambda: (
                conversation.query_one(tui_widgets_tools.ToolActivityRow).tool.argument_stream_tail
                == '{"path":"out'
            ),
            pilot,
            description="argument fragment",
        )
        row = conversation.query_one(tui_widgets_tools.ToolActivityRow)
        assert row.tool.status == "streaming"
        assert row.tool.argument_stream_tail == '{"path":"out'
        assert '{"path":"out' in str(row.render())

        chunks.put_nowait(
            ProviderStreamEvent(
                "tool_call_delta",
                tool_call_delta=ToolCallDelta(
                    index=0,
                    id_delta="call_streaming_tool",
                    arguments_delta='.txt","content":"hello"}',
                ),
            )
        )
        chunks.put_nowait(ProviderStreamEvent("done"))
        await _wait_until(
            lambda: bool(app.state.session.projection.pending_interactions),
            pilot,
            description="persisted tool approval",
        )
        row = conversation.query_one(tui_widgets_tools.ToolActivityRow)
        assert len(conversation.query(".tool-row")) == 1
        assert row.tool_call_id == "call_streaming_tool"
        assert row.tool.argument_stream_tail is None
        assert "out.txt" in str(row.render())
        assert '{"path":"out' not in str(row.render())
