import asyncio
import re
import sys
import threading

import pytest
from rich.control import Control
from textual import events
from textual.geometry import Size
from textual.widgets import Input, Static

import ouro.tui.workspace.conversation.layout as conversation_history
import ouro.tui.workspace.conversation.markdown_stream as conversation_history_markdown_stream
from ouro.kernel.ports.provider import StreamChunk
from ouro.tui.app import OuroTuiApp
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.widgets import StatusLine
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.view import ConversationView
from tests.tui.helpers import run_ready_app, wait_until


class OpenStream:
    def __init__(self):
        self.started = asyncio.Event()
        self.chunks = asyncio.Queue()

    async def stream(self, request):
        self.started.set()
        while True:
            chunk = await self.chunks.get()
            yield chunk
            if chunk.kind == "done":
                return

    def text(self, text):
        self.chunks.put_nowait(StreamChunk("text_delta", text))


async def open_window(window_client, home, title):
    provider = OpenStream()
    client = await window_client(home, provider, two_routes=True)
    session = await client.request(
        "POST", "/v1/sessions", title=title, input={"text": "Existing conversation"}
    )
    await asyncio.wait_for(provider.started.wait(), 5)
    return OuroTuiApp(client=client, resume_session_id=session["meta"]["session_id"]), provider


@pytest.mark.parametrize("target", ("message", "blank", "composer"))
async def test_stream_refresh_preserves_pointer_focus_and_terminal_blur(
    window_client, tmp_path, target
):
    app, provider = await open_window(window_client, tmp_path, "Pointer focus")
    async with run_ready_app(app, size=(100, 30)) as pilot:
        conversation = app.query_one(ConversationView)
        composer = app.query_one(Composer)
        composer.load_text("unsent draft")
        await pilot.pause()
        if target == "message":
            await pilot.click(
                conversation.query_one(ConversationHistory),
                offset=(3, 0),
            )
        elif target == "blank":
            await pilot.click(conversation, offset=(3, conversation.size.height - 1))
        expected = composer if target == "composer" else conversation
        assert app.focused is expected

        async def stream(sequence):
            provider.text(f"More text {sequence}. ")
            await wait_until(
                lambda: f"More text {sequence}." in app.state.session.projection.assistant_text,
                pilot,
                description="streamed text",
            )
            await pilot.pause()

        await stream(2)
        assert app.focused is expected
        app.post_message(events.AppBlur())
        await pilot.pause()
        assert not app.app_focus and app.focused is None
        await stream(3)
        assert not app.app_focus and app.focused is None
        assert not composer.has_focus
        app.post_message(events.AppFocus())
        await pilot.pause()
        assert app.focused is expected
        assert composer.text == "unsent draft"


@pytest.mark.parametrize("operation", ["_block_starts", "_render_entry_requests"])
async def test_session_dispatches_input_while_stream_rendering_is_pending(
    window_client, tmp_path, monkeypatch, operation
):
    app, provider = await open_window(window_client, tmp_path, "Typing while streaming")
    async with run_ready_app(app, size=(120, 40)) as pilot:
        await app.query_one(ConversationView).add_user("Existing conversation")
        await pilot.pause()
        composer = app.query_one(Composer)
        composer.focus()
        await pilot.pause()
        assert not composer.disabled
        assert app.focused is composer
        bounds = composer.region
        started, release = threading.Event(), threading.Event()
        render_module = (
            conversation_history_markdown_stream
            if operation == "_block_starts"
            else conversation_history
        )
        original = getattr(render_module, operation)

        def slow_render(*args, **kwargs):
            started.set()
            assert release.wait(5), "test did not release the background renderer"
            return original(*args, **kwargs)

        monkeypatch.setattr(render_module, operation, slow_render)
        provider.text("```python\n" + "print(1)\n" * 350 + "```\n\nNext")
        provider.text(" continuation")
        try:
            assert await asyncio.to_thread(started.wait, 2)
            expected = ""
            for key in ("\u4f60", "\u597d", "backspace", "\u754c"):
                deleting = key == "backspace"
                expected = expected[:-1] if deleting else expected + key
                app.post_message(events.Key(key, None if deleting else key))
                async with asyncio.timeout(1):
                    while composer.text != expected:
                        await asyncio.sleep(0.01)
            assert composer.region == bounds
            assert app.focused is composer
            assert app.cursor_position == composer.cursor_screen_offset
            assert not release.is_set()
        finally:
            release.set()
        await wait_until(
            lambda: app.state.session.projection.assistant_text.endswith("Next continuation"),
            pilot,
            description="complete streamed content",
        )
        assert composer.text == "\u4f60\u754c"


async def test_session_status_query_does_not_block_input_dispatch(
    window_client, tmp_path, monkeypatch
):
    app, provider = await open_window(window_client, tmp_path, "Status refresh")
    async with run_ready_app(app, size=(100, 30)) as pilot:
        await app.query_one(ConversationView).add_user("Existing conversation")
        await pilot.pause()
        entered, release = asyncio.Event(), asyncio.Event()

        async def read_interactions():
            entered.set()
            await release.wait()
            return ()

        monkeypatch.setattr(app.client.sessions, "agent_interactions", read_interactions)
        app.workspace.interactions.request_agent_interactions()
        presenting = app.workspace.interactions.runner.wait()
        assert presenting is not None
        try:
            await asyncio.wait_for(entered.wait(), 2)
            composer = app.query_one(Composer)
            app.post_message(events.Key("\u4f60", "\u4f60"))
            async with asyncio.timeout(1):
                while composer.text != "\u4f60":
                    await asyncio.sleep(0.01)
            assert app.focused is composer
            assert app.cursor_position == composer.cursor_screen_offset
        finally:
            release.set()
            await presenting
            await pilot.pause()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows terminal output adapter")
async def test_session_frames_preserve_editor_and_menu_cursor_during_live_updates(
    window_client, tmp_path, monkeypatch
):
    from textual.drivers.windows_driver import WindowsDriver

    from ouro.tui.terminal.driver import terminal_driver

    writes = []

    def start(driver):
        size = Size(*driver._size)
        driver.send_message(events.Resize(size, size))

    def write(driver, data):
        app = driver._app
        if not app.screen_stack:
            return
        cursor = app.screen.outer_size.clamp_offset(app.cursor_position)
        writes.append((data, Control.move_to(*cursor).segment.text))

    monkeypatch.setattr(WindowsDriver, "start_application_mode", start)
    monkeypatch.setattr(WindowsDriver, "stop_application_mode", lambda _: None)
    monkeypatch.setattr(WindowsDriver, "write", write)
    app, provider = await open_window(window_client, tmp_path, "Concurrent presentation")
    monkeypatch.setattr(app, "get_driver_class", lambda: terminal_driver(WindowsDriver))
    async with run_ready_app(app, headless=False, size=(120, 40)) as pilot:
        conversation = app.query_one(ConversationView)
        await conversation.add_user("Existing conversation")
        for index in range(45):
            await conversation.add_command_output(f"History {index}")
        await pilot.pause()
        conversation.scroll_home(animate=False, immediate=True)
        composer = app.query_one(Composer)
        bounds = composer.region
        held_scroll = conversation.scroll_y
        stop = asyncio.Event()

        async def stream():
            sequence = 0
            while not stop.is_set():
                sequence += 1
                text = f"Evidence {sequence} \u4e2d\u6587 **answer**.\n\n"
                provider.chunks.put_nowait(
                    StreamChunk("reasoning_delta" if sequence < 6 else "text_delta", text)
                )
                app.query_one(StatusLine).indicator.set_session_controls(
                    ("Plan",) if sequence % 2 else ()
                )
                await asyncio.sleep(0.02)
            return sequence

        writes.clear()
        producing = asyncio.create_task(stream())
        expected = ""
        try:
            for key in ("\u4f60", "\u597d", "x", "backspace") * 3:
                deleting = key == "backspace"
                expected = expected[:-1] if deleting else expected + key
                app.post_message(events.Key(key, None if deleting else key))
                async with asyncio.timeout(2):
                    while composer.text != expected:
                        await asyncio.sleep(0.01)
                assert composer.region == bounds
                assert app.cursor_position == composer.cursor_screen_offset
                assert app.focused is composer
                assert conversation.scroll_y == held_scroll
            app.action_menu("actions")
            async with asyncio.timeout(2):
                while not isinstance(app.screen, ChoiceScreen):
                    await asyncio.sleep(0.01)
            await pilot.pause()
            menu = app.screen
            menu_input = menu.query_one(Input)
            assert app.focused is menu_input
            assert app.state.session.projection is not None
            previous_sequence = len(app.state.session.projection.assistant_text) + len(
                app.state.session.projection.reasoning_text
            )
            app.refresh(layout=True)
            await wait_until(
                lambda: (
                    len(app.state.session.projection.assistant_text)
                    + len(app.state.session.projection.reasoning_text)
                    > previous_sequence
                ),
                pilot,
                description="stream projection advancing while the menu has focus",
            )
            await pilot.pause()
            assert app.screen is menu and app.focused is menu_input
            assert app.cursor_position == menu_input.cursor_screen_offset
            assert composer.text == expected
        finally:
            stop.set()
            last_sequence = await producing
        await wait_until(
            lambda: f"Evidence {last_sequence} " in app.state.session.projection.assistant_text,
            pilot,
            description="all frames delivered",
        )
        frames = [(data, cursor) for data, cursor in writes if re.search(r"\x1b\[\d+;\d+H", data)]
        assert len(frames) > 5
        assert all(data.endswith(cursor) for data, cursor in frames), [
            (data[-100:], cursor) for data, cursor in frames if not data.endswith(cursor)
        ]


async def test_cancelling_transcript_removal_preserves_widget_teardown(window_client, tmp_path):
    entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class SlowUnmount(Static):
        async def on_unmount(self):
            entered.set()
            await release.wait()
            finished.set()

    app = OuroTuiApp(client=await window_client(tmp_path, two_routes=True))
    async with run_ready_app(app) as pilot:
        conversation = app.query_one(ConversationView)
        child = SlowUnmount("Live output")
        await conversation._transcript.mount(child)
        removal = asyncio.create_task(conversation._clear_live_transcript())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            removal.cancel()
            with pytest.raises(asyncio.CancelledError):
                await removal
        finally:
            release.set()
        await asyncio.wait_for(finished.wait(), 2)
        await pilot.pause()
        assert not child.is_attached


async def test_closing_session_cancels_pending_presentation_without_waiting_for_render(
    window_client, tmp_path, monkeypatch
):
    app, provider = await open_window(window_client, tmp_path, "Close during render")
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = conversation_history_markdown_stream._block_starts

    def slow_parse(source):
        started.set()
        try:
            assert release.wait(5)
            return original(source)
        finally:
            finished.set()

    try:
        async with run_ready_app(app, size=(100, 30)):
            monkeypatch.setattr(conversation_history_markdown_stream, "_block_starts", slow_parse)
            provider.text("```\n" + "code\n" * 500)
            assert await asyncio.to_thread(started.wait, 2)
            app.exit()
        assert not finished.is_set()
        assert app.state.session.observation is None or app.state.session.observation.closed
        assert not app.state.session.surface_lock.locked()
    finally:
        release.set()
        assert await asyncio.to_thread(finished.wait, 2)
