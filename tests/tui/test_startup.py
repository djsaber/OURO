import asyncio
import os
from io import StringIO
from threading import Event, current_thread

import pytest
from textual import events
from textual.app import App
from textual.drivers.headless_driver import HeadlessDriver
from textual.widgets import Static

from ouro.cli.main import main
from ouro.server.client import EngineClient
from ouro.tui.app import OuroTuiApp
from ouro.tui.terminal.startup import TerminalStartup, startup_driver, startup_screen_class
from tests.tui.helpers import wait_for_workers


def test_redirected_startup_does_not_emit_terminal_controls(monkeypatch):
    output = StringIO()
    monkeypatch.setattr("sys.stdout", output)
    with TerminalStartup() as feedback:
        feedback.stop()
    assert output.getvalue() == ""


def test_default_cli_shows_startup_feedback_and_restores_cursor_on_interrupt(monkeypatch):
    advanced = Event()
    owner = current_thread()

    class Terminal(StringIO):
        def isatty(self):
            return True

        def fileno(self):
            return 1

        def flush(self):
            if current_thread() is not owner:
                advanced.set()

    output = Terminal()
    monkeypatch.setattr("sys.stdout", output)
    monkeypatch.setattr("sys.stdin", output)
    monkeypatch.setattr("os.get_terminal_size", lambda _: os.terminal_size((80, 24)))

    def interrupt(*, startup):
        assert startup.active
        assert "Ctrl+C" in output.getvalue()
        assert advanced.wait(5)
        raise KeyboardInterrupt

    monkeypatch.setattr("ouro.tui.entry.run_tui", interrupt)
    assert main([]) == 130
    assert output.getvalue().endswith("\x1b[?25h")


async def test_terminal_handoff_preserves_first_frame_but_resume_enters_alternate_screen(
    monkeypatch,
):
    output = StringIO()
    monkeypatch.setattr(output, "isatty", lambda: True)
    monkeypatch.setattr(output, "fileno", lambda: 1)
    monkeypatch.setattr("sys.stdout", output)
    monkeypatch.setattr("sys.stdin", output)
    monkeypatch.setattr("os.get_terminal_size", lambda _: os.terminal_size((80, 24)))
    writes = []

    class PlatformDriver(HeadlessDriver):
        def start_application_mode(self):
            assert not feedback.active
            self.write("\x1b[?1049h")
            self.write("\x1b[?25l")

        def write(self, text):
            writes.append(text)

    with TerminalStartup() as feedback:
        driver = startup_driver(PlatformDriver, feedback)(App())
        driver.start_application_mode()
        assert writes == ["\x1b[?25l"]
        writes.clear()
        driver.start_application_mode()
        assert writes == ["\x1b[?1049h", "\x1b[?25l"]


async def test_startup_animation_stops_on_failure_and_unmount():
    app = App()
    startup_screen = startup_screen_class()
    screen = startup_screen()
    async with app.run_test(size=(40, 12)) as pilot:
        await app.push_screen(screen)
        await pilot.pause()
        screen.show_error("Cannot open data")
        assert "Cannot open data" in screen.query_one("#startup-message", Static).render().plain
        assert screen._timer._task is None
        await app.pop_screen()
        assert screen._timer._task is None


async def test_early_connection_error_reaches_the_startup_screen(tmp_path):
    connection = asyncio.get_running_loop().create_future()
    connection.set_exception(ConnectionError("Engine unavailable"))
    app = OuroTuiApp(home=tmp_path, client=connection)
    async with app.run_test(size=(80, 24)) as pilot:
        await wait_for_workers(app, (w for w in app.workers if w.name == "tui-start"))
        message = app.screen.query_one("#startup-message", Static).render().plain
        assert "Engine unavailable" in message
        await pilot.press("ctrl+q")
    assert app.return_value == 0


@pytest.mark.parametrize("key", ["ctrl+c", "ctrl+q"])
async def test_startup_exit_keeps_feedback_visible_until_owned_construction_settles(
    tmp_path, window_client, monkeypatch, key
):
    entered, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    client = await window_client(tmp_path)

    closed = asyncio.Event()
    close = client.close

    def close_client():
        close()
        closed.set()

    monkeypatch.setattr(client, "close", close_client)

    async def connect(*_, **__):
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
            client.close()
            raise
        return client

    monkeypatch.setattr(EngineClient, "connect", connect)
    app = OuroTuiApp(home=tmp_path)
    start = app.client.start

    async def starting():
        try:
            return await start()
        finally:
            cancelled.set()

    monkeypatch.setattr(app.client, "start", starting)
    async with app.run_test(size=(80, 24)):
        try:
            await asyncio.wait_for(entered.wait(), 5)
            with app.batch_update():
                app.post_message(events.Key(key, None))
                async with asyncio.timeout(5):
                    while not app.state.closing:
                        await asyncio.sleep(0.01)
                assert isinstance(app.screen, startup_screen_class())
                assert app.screen.query_one("#startup-message", Static).render().plain == "Exiting…"
                assert app.return_value is None
                assert not closed.is_set()
                release.set()
                await asyncio.wait_for(cancelled.wait(), 5)
                async with asyncio.timeout(5):
                    while app.return_value is None:
                        await asyncio.sleep(0.01)
        finally:
            release.set()
    assert closed.is_set()
    assert app.return_value == 0
