from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import ouro.tui.workspace.conversation.reasoning as tui_reasoning
import ouro.tui.workspace.conversation.renderer as history_rendering
import ouro.tui.workspace.conversation.tools as tui_widgets_tools
from ouro.kernel.ports.provider import StreamChunk
from ouro.tui.app import OuroTuiApp
from ouro.tui.ui.widgets import ActivityIndicator
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.renderer import (
    AssistantTailLines,
)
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


async def test_reasoning_freeze_and_reexpand_reuse_live_body(window_client, tmp_path, monkeypatch):
    app = OuroTuiApp(client=await window_client(tmp_path))
    async with run_ready_app(app, size=(100, 32)) as pilot:
        conversation = app.query_one(ConversationView)
        await conversation.set_reasoning_expanded(True)
        await conversation.append_reasoning("Thought 中文 with **literal** syntax. " * 1600)
        await pilot.pause()
        body = app.query_one(AssistantTurn).reasoning._content
        await body.wait_until_rendered()
        assert body._render_width > 0

        def unexpected_preparation(*args, **kwargs):
            raise AssertionError("completed reasoning must not be wrapped again")

        monkeypatch.setattr(history_rendering, "_prepare_reasoning_layout", unexpected_preparation)
        await conversation.finish_assistant()
        history = app.query_one(ConversationHistory)
        assert "Thought 中文" in history.rendered_text
        await history.toggle_reasoning(0)
        await history.toggle_reasoning(0)
        assert "Thought 中文" in history.rendered_text


@pytest.mark.asyncio
async def test_streaming_assistant_renders_completed_source_lines_once(
    window_client,
    tmp_path: Path,
    monkeypatch,
) -> None:
    rendered_source: list[str] = []
    real_render = history_rendering._render_stream_line

    def counting_render(line, **kwargs):
        if kwargs["plain"]:
            rendered_source.append(line)
        return real_render(line, **kwargs)

    monkeypatch.setattr(history_rendering, "_render_stream_line", counting_render)
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(80, 24)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.append_assistant("first")
        await conversation.append_assistant("\n")
        await _wait_until(
            lambda: "first" in rendered_source, pilot, description="first completed line rendered"
        )

        live_turn = conversation.query_one(AssistantTurn)
        assert rendered_source.count("first") == 1

        await conversation.append_assistant("second")
        await conversation.append_assistant(" grows")
        await pilot.pause()

        assert live_turn.tail.text == "first\nsecond grows"
        assert rendered_source.count("first") == 1
        assert "first" in live_turn.tail.rendered_text
        assert "second grows" in live_turn.tail.rendered_text

        rendered_source.clear()
        fragments = ("x" * 1024,) * 32
        for fragment in fragments:
            await conversation.append_assistant(fragment)
        await pilot.pause()

        width = live_turn.tail.content_region.width
        assert width > 0
        assert rendered_source
        assert max(len(line) for line in rendered_source) <= width
        assert sum(len(line) for line in rendered_source) <= len("".join(fragments)) + (
            len(fragments) * width * 2
        )


@pytest.mark.asyncio
async def test_first_assistant_chunk_uses_the_mounted_live_surface(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(80, 24)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        turn = conversation.query_one(AssistantTurn)
        assert not turn.display
        original_mount = conversation._transcript.mount
        mounted_sources: list[str] = []

        async def record_mount(*widgets, **kwargs):
            mounted_sources.extend(
                widget.source for widget in widgets if isinstance(widget, AssistantTurn)
            )
            return await original_mount(*widgets, **kwargs)

        monkeypatch.setattr(conversation._transcript, "mount", record_mount)

        await conversation.append_assistant("first ")

        assert mounted_sources == []
        assert conversation.query_one(AssistantTurn) is turn
        assert turn.source == "first "
        assert turn.display


@pytest.mark.asyncio
async def test_streaming_tail_skips_layout_when_visual_height_is_unchanged(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 24)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.append_assistant("prefix")
        tail = conversation.query_one(AssistantTailLines)
        await _wait_until(
            lambda: tail._render_width > 0 and bool(tail.rendered_text),
            pilot,
            description="initial assistant tail layout",
        )
        refresh_layouts: list[bool] = []

        def record_refresh(*_regions, **kwargs):
            refresh_layouts.append(bool(kwargs.get("layout")))
            return tail

        monkeypatch.setattr(tail, "refresh", record_refresh)
        await conversation.append_assistant(" suffix")

        assert refresh_layouts == [False]
        assert tail.text == "prefix suffix"


async def streaming_window(window_client, home, *, approval_mode="approval"):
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
    app, chunks = await streaming_window(window_client, tmp_path, approval_mode="auto")
    async with run_ready_app(app) as pilot:
        indicator = app.query_one(ActivityIndicator)
        chunks.put_nowait(
            StreamChunk(
                "tool_call_delta",
                detail={
                    "index": 0,
                    "id_delta": "read",
                    "name_delta": "Read",
                    "arguments_delta": None,
                },
            )
        )
        await _wait_until(
            lambda: "Preparing tool call" in visible_label(indicator),
            pilot,
            description="tool name received before its arguments",
        )
        chunks.put_nowait(
            StreamChunk(
                "tool_call_delta", detail={"index": 0, "arguments_delta": '{"path":"note.txt"}'}
            )
        )
        chunks.put_nowait(StreamChunk("done"))
        chunks.put_nowait(StreamChunk("text_delta", "The note says hello."))
        chunks.put_nowait(StreamChunk("done"))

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
            chunks.put_nowait(StreamChunk("reasoning_delta", fragment))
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
async def test_reasoning_stream_renders_each_completed_line_once(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, chunks = await streaming_window(window_client, tmp_path)

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        await app.query_one(ConversationView).set_reasoning_expanded(True)
        fragments = tuple(f"thought {number}\n" for number in range(40))

        rendered: list[str] = []
        original_render = history_rendering._render_stream_line

        def counting_render(line, **kwargs):
            if not kwargs["plain"]:
                rendered.append(line)
            return original_render(line, **kwargs)

        monkeypatch.setattr(history_rendering, "_render_stream_line", counting_render)
        for fragment in fragments:
            chunks.put_nowait(StreamChunk("reasoning_delta", fragment))
        await _wait_until(
            lambda: app.state.session.projection.reasoning_text == "".join(fragments),
            pilot,
            description="reasoning fragments delivered",
        )

        expected_lines = [f"thought {number}" for number in range(40)]
        body = app.query_one(AssistantTurn).reasoning._content
        await body.wait_until_rendered()
        assert rendered == expected_lines
        assert body.text == "".join(f"{line}\n" for line in expected_lines)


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
            chunks.put_nowait(StreamChunk("reasoning_delta", fragment))
        await _wait_until(
            lambda: app.state.session.projection.reasoning_text == "".join(fragments),
            pilot,
            description="reasoning fragments delivered",
        )

        body = app.query_one(AssistantTurn).reasoning._content
        assert body.text == text
        await body.wait_until_rendered()
        console = app.console
        options = console.options.update_width(body._render_width)
        from ouro.tui.terminal.wrapping import ProseText

        lines = console.render_lines(
            ProseText(text), options.update_width(body._render_width - 2), pad=False
        )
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
        assert turn.reasoning._timer is None

        conversation.begin_model_request(run_id="next_run")
        await conversation.append_reasoning("Next thought", started_at=now)
        await pilot.pause()
        assert conversation.query_one(AssistantTurn) is turn
        assert turn.run_id == "next_run"
        assert turn.reasoning.text == "Next thought"
        assert turn.reasoning.duration_seconds is None
        assert turn.reasoning._elapsed_seconds() == 0
        clock[0] += 2
        assert turn.reasoning._elapsed_seconds() == 2
        assert turn.reasoning._timer is not None
        await conversation.finish_assistant()
        assert turn.reasoning._timer is None


@pytest.mark.asyncio
async def test_streaming_tool_row_mounts_after_its_name_and_updates_in_place_on_start(
    window_client,
    tmp_path: Path,
) -> None:
    app, chunks = await streaming_window(window_client, tmp_path)
    async with run_ready_app(app, size=(100, 32)) as pilot:
        conversation = app.query_one(ConversationView)
        chunks.put_nowait(
            StreamChunk("tool_call_delta", detail={"index": 0, "name_delta": "Write"})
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
        provisional_id = row.tool_call_id

        chunks.put_nowait(
            StreamChunk("tool_call_delta", detail={"index": 0, "arguments_delta": '{"path":"out'})
        )
        await _wait_until(
            lambda: row.tool.argument_stream_tail == '{"path":"out',
            pilot,
            description="argument fragment",
        )
        assert conversation.query_one(tui_widgets_tools.ToolActivityRow) is row
        assert row.tool.status == "streaming"
        assert row.tool.argument_stream_tail == '{"path":"out'
        assert '{"path":"out' in str(row.render())

        chunks.put_nowait(
            StreamChunk(
                "tool_call_delta",
                detail={
                    "index": 0,
                    "id_delta": "call_streaming_tool",
                    "arguments_delta": '.txt","content":"hello"}',
                },
            )
        )
        chunks.put_nowait(StreamChunk("done"))
        await _wait_until(
            lambda: bool(app.state.session.projection.pending_interactions),
            pilot,
            description="persisted tool approval",
        )
        assert conversation.query_one(tui_widgets_tools.ToolActivityRow) is row
        assert len(conversation.query(".tool-row")) == 1
        assert provisional_id not in conversation._tools
        assert conversation._tools["call_streaming_tool"] is row
        assert row.tool.argument_stream_tail is None
        assert "out.txt" in str(row.render())
        assert '{"path":"out' not in str(row.render())
