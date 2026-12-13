"""Terminal modes, native Windows frame output and system clipboard access."""


import os
import sys
from collections.abc import Generator
from contextlib import contextmanager
from functools import cache
from typing import TYPE_CHECKING, NamedTuple, TextIO

if TYPE_CHECKING:
    from textual.driver import Driver

if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _GET_CONSOLE_MODE = _KERNEL32.GetConsoleMode
    _GET_CONSOLE_MODE.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _GET_CONSOLE_MODE.restype = wintypes.BOOL
    _WRITE_CONSOLE = _KERNEL32.WriteConsoleW
    _WRITE_CONSOLE.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    _WRITE_CONSOLE.restype = wintypes.BOOL

_TITLE_ESCAPE = "\x1b]0;{title}\x07"
_TUI_RESET_ESCAPE = (
    "\x1b[?1000l"  # Mouse button tracking.
    "\x1b[?1002l"  # Mouse drag tracking.
    "\x1b[?1003l"  # All mouse motion tracking.
    "\x1b[?1015l"  # Extended mouse coordinates.
    "\x1b[?1006l"  # SGR mouse coordinates.
    "\x1b[?2004l"  # Bracketed paste.
    "\x1b[?1004l"  # Focus reporting.
    "\x1b[<u"  # Kitty keyboard protocol.
    "\x1b[?1049l"  # Alternate screen.
    "\x1b[?25h"  # Cursor visibility.
)
_ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004


class _WindowsConsoleState(NamedTuple):
    input_handle: int | None
    input_mode: int | None
    output_handle: int | None
    output_mode: int | None


def set_terminal_title(title: str, *, stream: TextIO | None = None) -> bool:
    """Set the terminal tab title without making TUI startup depend on it."""

    output = stream if stream is not None else sys.stdout
    try:
        if not output.isatty():
            return False
        safe_title = "".join(character for character in title if character.isprintable())
        output.write(_TITLE_ESCAPE.format(title=safe_title))
        output.flush()
    except OSError, ValueError:
        return False
    return True


@contextmanager
def tui_terminal_guard(
    *,
    input_stream: TextIO | None = None,
    output_stream: TextIO | None = None,
) -> Generator[None]:
    """Restore terminal modes if the TUI exits through an exceptional path.

    Textual owns the terminal while it is running and remains responsible for its
    normal lifecycle. This guard is deliberately limited to the Host boundary: it
    records Windows console modes before Textual starts, then performs an idempotent
    protocol reset and restores those modes before returning to the invoking shell.
    """

    terminal_in = input_stream if input_stream is not None else sys.__stdin__
    terminal_out = output_stream if output_stream is not None else sys.__stdout__
    console_state = _capture_windows_console_state(terminal_in, terminal_out)
    with _tui_color_environment():
        try:
            _enable_windows_terminal_sequences(console_state)
            yield
        finally:
            _enable_windows_terminal_sequences(console_state)
            try:
                _write_tui_reset(terminal_out)
            finally:
                _restore_windows_console_state(console_state)


@contextmanager
def _tui_color_environment() -> Generator[None]:
    """Fill missing RGB capability hints for known modern xterm hosts.

    WSL can retain TERM=xterm-256color without forwarding COLORTERM, causing
    Rich's Unix auto detection to quantize RGB colors. Keep explicit capability
    declarations and Textual overrides authoritative; don't infer RGB support
    for other terminals or intervening screen/tmux sessions.
    """

    color_term = os.environ.get("COLORTERM")
    term = os.environ.get("TERM", "").strip().lower()
    color_system = os.environ.get("TEXTUAL_COLOR_SYSTEM", "auto")
    modern_host = (
        os.environ.get("TERM_PROGRAM") == "vscode"
        or bool(os.environ.get("WT_SESSION"))
        or bool(os.environ.get("WSL_DISTRO_NAME"))
    )
    if (
        color_term
        or color_system != "auto"
        or term not in {"xterm", "xterm-256color"}
        or not modern_host
    ):
        yield
        return
    os.environ["COLORTERM"] = "truecolor"
    try:
        yield
    finally:
        if color_term is None:
            os.environ.pop("COLORTERM", None)
        else:
            os.environ["COLORTERM"] = color_term


def _write_tui_reset(stream: TextIO | None) -> bool:
    if stream is None:
        return False
    try:
        if not stream.isatty():
            return False
        stream.write(_TUI_RESET_ESCAPE)
        stream.flush()
    except OSError, ValueError:
        return False
    return True


def _capture_windows_console_state(
    input_stream: TextIO | None,
    output_stream: TextIO | None,
) -> _WindowsConsoleState | None:
    if sys.platform != "win32":
        return None
    input_handle, input_mode = _windows_console_handle_and_mode(input_stream)
    output_handle, output_mode = _windows_console_handle_and_mode(output_stream)
    if input_handle is None and output_handle is None:
        return None
    return _WindowsConsoleState(input_handle, input_mode, output_handle, output_mode)


def _windows_console_handle_and_mode(stream: TextIO | None) -> tuple[int | None, int | None]:
    if stream is None:
        return None, None
    try:
        handle = msvcrt.get_osfhandle(stream.fileno())
        mode = wintypes.DWORD()
        if not _GET_CONSOLE_MODE(handle, ctypes.byref(mode)):
            return None, None
    except OSError, ValueError:
        return None, None
    return handle, mode.value


def _enable_windows_terminal_sequences(state: _WindowsConsoleState | None) -> None:
    if state is None:
        return
    if state.output_handle is not None and state.output_mode is not None:
        _set_windows_console_mode(
            state.output_handle,
            state.output_mode | _ENABLE_VIRTUAL_TERMINAL_PROCESSING,
        )


def _restore_windows_console_state(state: _WindowsConsoleState | None) -> None:
    if state is None:
        return
    if state.input_handle is not None:
        _flush_windows_console_input(state.input_handle)
        if state.input_mode is not None:
            _set_windows_console_mode(state.input_handle, state.input_mode)
    if state.output_handle is not None and state.output_mode is not None:
        _set_windows_console_mode(state.output_handle, state.output_mode)


def _set_windows_console_mode(handle: int, mode: int) -> bool:
    try:
        set_console_mode = _KERNEL32.SetConsoleMode
        set_console_mode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        set_console_mode.restype = wintypes.BOOL
        return bool(set_console_mode(handle, mode))
    except OSError, ValueError:
        return False


def _flush_windows_console_input(handle: int) -> bool:
    try:
        flush_console_input = _KERNEL32.FlushConsoleInputBuffer
        flush_console_input.argtypes = [wintypes.HANDLE]
        flush_console_input.restype = wintypes.BOOL
        return bool(flush_console_input(handle))
    except OSError, ValueError:
        return False


class ConsoleOutput:
    """Write to a borrowed stream without taking ownership of its console handle."""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        handle = msvcrt.get_osfhandle(stream.fileno())
        self._handle = handle if _GET_CONSOLE_MODE(handle, wintypes.DWORD()) else None

    def fileno(self) -> int:
        return self._stream.fileno()

    def isatty(self) -> bool:
        return self._stream.isatty()

    def write(self, text: str) -> int:
        if self._handle is None:
            return self._stream.write(text)
        if not text:
            return 0
        # Keep frame and cursor restore atomic for IME clients. WriteConsoleW counts UTF-16 units.
        encoded = text.encode("utf-16-le")
        units = len(encoded) // 2
        written = wintypes.DWORD()
        if not _WRITE_CONSOLE(self._handle, encoded, units, ctypes.byref(written), None):
            raise ctypes.WinError(ctypes.get_last_error())
        if written.value != units:
            raise OSError(
                f"Incomplete console frame: wrote {written.value} of {units} UTF-16 units"
            )
        return len(text)

    def flush(self) -> None:
        self._stream.flush()


@cache
def terminal_driver(driver_class: type[Driver]) -> type[Driver]:
    """Adapt the native Windows driver and preserve Textual's other driver choices."""
    if sys.platform != "win32":
        return driver_class

    from textual.drivers.windows_driver import WindowsDriver

    if driver_class is not WindowsDriver:
        return driver_class

    from textual import events
    from textual.app import App
    from textual.message import Message

    from ouro.tui.terminal.rendering import normalize_windows_alt_key

    _VK_MENU = 0x12
    _KEY_DOWN = 0x8000
    _USER32 = ctypes.WinDLL("user32", use_last_error=True)
    _GET_ASYNC_KEY_STATE = _USER32.GetAsyncKeyState
    _GET_ASYNC_KEY_STATE.argtypes = [ctypes.c_int]
    _GET_ASYNC_KEY_STATE.restype = ctypes.c_short

    def _alt_pressed() -> bool:
        return bool(_GET_ASYNC_KEY_STATE(_VK_MENU) & _KEY_DOWN)

    class OuroWindowsDriver(WindowsDriver):
        """Keep frame boundaries and key modifiers intact at the Windows console boundary."""

        def __init__(
            self,
            app: App,
            *,
            debug: bool = False,
            mouse: bool = True,
            size: tuple[int, int] | None = None,
        ) -> None:
            super().__init__(app, debug=debug, mouse=mouse, size=size)
            assert self._file is not None
            self._file = ConsoleOutput(self._file)  # type: ignore[assignment]
            self._output: list[str] = []

        def write(self, data: str) -> None:
            if not self._output:
                self._loop.call_soon(self.flush)
            self._output.append(data)

        def flush(self) -> None:
            if self._output:
                frame = "".join(self._output)
                self._output.clear()
                super().write(frame)

        def close(self) -> None:
            self.flush()
            super().close()

        def start_application_mode(self) -> None:
            super().start_application_mode()
            self.write("\x1b[?2026$p")
            self.flush()

        def process_message(self, message: Message) -> None:
            if isinstance(message, events.Key):
                message = normalize_windows_alt_key(
                    message,
                    alt_pressed=_alt_pressed(),
                )
            super().process_message(message)

    return OuroWindowsDriver


class ClipboardReadError(RuntimeError):
    """The host system clipboard could not provide pasteable text or file paths."""


class ClipboardWriteError(OSError):
    """The host system clipboard could not accept plain text."""


def read_system_clipboard() -> str:
    """Normalize clipboard text or native file paths into the terminal paste format."""
    import pyperclip

    try:
        text = pyperclip.paste()
        if text == "" and sys.platform == "win32":
            return "\n".join(f'"{path}"' for path in read_file_paths())
    except (OSError, pyperclip.PyperclipException) as exc:
        raise ClipboardReadError("System clipboard is unavailable") from exc
    if not isinstance(text, str):
        raise ClipboardReadError("System clipboard does not contain plain text")
    return text


def write_system_clipboard(text: str) -> None:
    """Write plain text to the host clipboard through one platform boundary."""

    import pyperclip

    try:
        pyperclip.copy(text)
    except (OSError, pyperclip.PyperclipException) as exc:
        raise ClipboardWriteError("System clipboard is unavailable") from exc


_CF_HDROP = 15


def read_file_paths() -> tuple[str, ...]:
    """Copy CF_HDROP paths while the clipboard handle is valid."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    if not user32.IsClipboardFormatAvailable(_CF_HDROP):
        return ()
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    query_file = shell32.DragQueryFileW
    query_file.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
    query_file.restype = wintypes.UINT
    if not user32.OpenClipboard(None):
        raise ctypes.WinError()
    try:
        handle = user32.GetClipboardData(_CF_HDROP)
        if not handle:
            raise ctypes.WinError()
        paths = []
        for index in range(query_file(handle, 0xFFFFFFFF, None, 0)):
            length = query_file(handle, index, None, 0)
            buffer = ctypes.create_unicode_buffer(length + 1)
            if not length or query_file(handle, index, buffer, len(buffer)) != length:
                raise OSError("Could not read a file path from the clipboard")
            paths.append(buffer.value)
        return tuple(paths)
    finally:
        if not user32.CloseClipboard():
            raise ctypes.WinError()
