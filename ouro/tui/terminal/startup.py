"""Dependency-free startup artwork and terminal ownership before Textual starts."""

import os
import sys
from contextlib import ExitStack
from functools import cache
from threading import Event, Thread
from time import monotonic
from typing import TYPE_CHECKING

from ouro import __version__
from ouro.tui.terminal.driver import set_terminal_title, tui_terminal_guard

if TYPE_CHECKING:
    from textual.driver import Driver

BRAND = "O U R O"
BACKGROUND = "#0c0c0c"
FOREGROUND = "#ababab"
MUTED = "#545454"
SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
FRAME_INTERVAL = 0.08
EXIT_HINT = "Ctrl+C exting"


def startup_frame() -> int:
    """Keep the animation phase continuous across terminal ownership changes."""
    return int(monotonic() / FRAME_INTERVAL)


def startup_message(frame: int) -> str:
    return f"{SPINNER_FRAMES[frame % len(SPINNER_FRAMES)]} {EXIT_HINT}"


def startup_lines(frame: int, *, width: int) -> tuple[str, ...]:
    message = startup_message(frame)
    art_width = min(width, len(message))
    brand = (" " * max(0, (art_width - len(BRAND)) // 2) + BRAND).ljust(art_width)
    return brand[:art_width], "", message[:art_width]


class TerminalStartup:
    """Draw the first frame and stop writing before the TUI driver takes over."""

    def __init__(self, *, enabled: bool = True) -> None:
        self._enabled = enabled
        self._resources = ExitStack()
        self._entered = False
        self._stop = Event()
        self._thread: Thread | None = None
        self._stream = sys.stdout
        self._size: os.terminal_size | None = None
        self._lines: tuple[str, ...] = ()

    def __enter__(self) -> TerminalStartup:
        try:
            if self._enabled:
                self.start()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def start(self) -> None:
        if self._thread is not None:
            return
        if not self._entered:
            self._resources.enter_context(
                tui_terminal_guard(input_stream=sys.stdin, output_stream=self._stream)
            )
            self._entered = True
            set_terminal_title("OURO", stream=self._stream)
        if not self._stream.isatty() or not sys.stdin.isatty():
            return
        self._stop.clear()
        self._size = None
        self._stream.write("\x1b[?1049h\x1b[?25l")
        self._draw()
        self._thread = Thread(target=self._animate, name="ouro-startup", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None

    @property
    def active(self) -> bool:
        return self._thread is not None

    def close(self) -> None:
        self.stop()
        self._resources.close()

    def _animate(self) -> None:
        while not self._stop.wait(FRAME_INTERVAL):
            self._draw()

    def _draw(self) -> None:
        size = os.get_terminal_size(self._stream.fileno())
        lines = startup_lines(startup_frame(), width=size.columns)
        width = max(map(len, lines))
        row = max(1, (size.lines - len(lines)) // 2 + 1)
        column = max(1, (size.columns - width) // 2 + 1)
        output = ["\x1b[48;2;12;12;12m"]
        resized = size != self._size
        if resized:
            # ConPTY may erase using the default background instead of the active SGR color.
            output.extend(
                f"\x1b[{line};1H" + " " * size.columns for line in range(1, size.lines + 1)
            )
            self._size = size
            self._lines = ()
        for index, line in enumerate(lines[: size.lines]):
            if index < len(self._lines) and line == self._lines[index]:
                continue
            output.append(f"\x1b[{row + index};{column}H")
            output.append("\x1b[1m" if index == 0 else "\x1b[22m")
            output.append("\x1b[38;2;171;171;171m")
            if index == len(lines) - 1:
                output.append(line[:2] + "\x1b[38;2;84;84;84m" + line[2:])
            else:
                output.append(line)
        if resized:
            version = f"v{__version__}"
            version_column = max(1, size.columns - len(version) - 1)
            output.append(
                f"\x1b[{size.lines};{version_column}H\x1b[22m\x1b[38;2;103;103;103m{version}"
            )
        output.append("\x1b[0m")
        self._stream.write("".join(output))
        self._stream.flush()
        self._lines = lines


def startup_driver(driver_class: type[Driver], startup: TerminalStartup) -> type[Driver]:
    class StartupDriver(driver_class):  # type: ignore[valid-type, misc]
        _preserve_startup = False

        def start_application_mode(self) -> None:
            self._preserve_startup = startup.active
            startup.stop()
            try:
                super().start_application_mode()
            finally:
                self._preserve_startup = False

        def write(self, data: str) -> None:
            # Re-entering the Windows Terminal alternate screen clears the startup frame.
            if self._preserve_startup and data == "\x1b[?1049h":
                return
            super().write(data)

    return StartupDriver


@cache
def startup_screen_class() -> type:
    """Load the Textual surface only after the terminal has painted its first frame."""
    from rich.text import Text
    from textual.app import ComposeResult
    from textual.binding import Binding
    from textual.containers import Vertical
    from textual.screen import Screen
    from textual.widgets import Static

    class StartupScreen(Screen):
        DEFAULT_CSS = """
        StartupScreen { align: center middle; layers: artwork footer; }
        StartupScreen > Vertical { height: auto; max-width: 100%; layer: artwork; }
        StartupScreen > #startup-version {
            dock: bottom; layer: footer; width: 100%; height: 1;
            padding: 0 2; color: #676767; text-style: none; text-align: right;
        }
        StartupScreen > Vertical Static { width: 1fr; height: auto; text-align: center; }
        StartupScreen #startup-brand { height: 1; margin-bottom: 1; text-style: bold; }
        StartupScreen #startup-message { text-wrap: nowrap; text-overflow: clip; }
        """
        BINDINGS = [Binding("ctrl+c,ctrl+q", "app.quit", "Quit", show=False, priority=True)]

        def __init__(self) -> None:
            super().__init__()
            self.styles.background = BACKGROUND
            self._brand = Static(BRAND, id="startup-brand")
            self._message = Static(startup_message(startup_frame()), id="startup-message")
            self._message.styles.color = MUTED
            self._art = Vertical(self._brand, self._message)
            self._art.styles.width = len(startup_message(0))
            self._art.styles.color = FOREGROUND

        def compose(self) -> ComposeResult:
            yield self._art
            yield Static(f"v{__version__}", id="startup-version")

        def on_mount(self) -> None:
            self._advance()
            self._timer = self.set_interval(FRAME_INTERVAL, self._advance)

        def on_unmount(self) -> None:
            self._timer.stop()

        def show_error(self, message: str) -> None:
            self._timer.stop()
            self._message.styles.text_wrap = "wrap"
            content = Text(message, style="#c17b7b")
            content.append(f"\n\n{EXIT_HINT}", style=MUTED)
            self._message.update(content)

        def show_exiting(self) -> None:
            self._timer.stop()
            self._message.update(Text("Exiting…", style=FOREGROUND))

        def _advance(self) -> None:
            message = startup_message(startup_frame())
            content = Text(message[:2], style=FOREGROUND)
            content.append(message[2:], style=MUTED)
            self._message.update(content, layout=False)

    return StartupScreen
