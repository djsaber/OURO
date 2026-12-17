"""Isolated Monty protocol. The host owns the child until the OS reports its exit."""

import asyncio
import os
import signal
import subprocess
import sys
import tokenize
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import datetime
from functools import lru_cache
from importlib import import_module
from importlib.metadata import distribution, version
from io import StringIO
from pathlib import Path
from typing import Any

from ouro.kernel.errors import ConfigError
from ouro.kernel.ports.tools import ProgramCompleted, ToolRequest
from ouro.kernel.program import ProgramError
from ouro.kernel.values import JsonObject


def worker_path() -> Path:
    """The wheel may be in a different scripts directory from the Python launcher."""
    name = "monty.exe" if os.name == "nt" else "monty"
    files = distribution("pydantic-monty-runtime").files or ()
    for entry in files:
        if entry.name == name:
            return Path(str(entry.locate())).resolve(strict=True)
    raise FileNotFoundError("No Monty worker in the installed runtime manifest")


@lru_cache(maxsize=1)
def _verify_binary(path: Path, revision: tuple[int, int, int]) -> None:
    # Recheck the installed file on each admission. Spawn only for a new binary.
    runtime = subprocess.check_output([path, "--version"], text=True, timeout=2)
    if runtime.strip() != "monty-runtime 1.7.0":
        raise ValueError("unqualified worker")


def require_runtime() -> None:
    """Called only for an explicit opt-in or resuming an admitted program."""
    try:
        if sys.platform not in {"win32", "linux", "darwin"}:
            raise ValueError(f"unsupported worker platform {sys.platform}")
        for package in ("pydantic-monty", "pydantic-monty-runtime", "pydantic-monty-client"):
            if version(package) != "1.7.0":
                raise ValueError(f"unqualified {package} version")
        import_module("pydantic_monty")
        psutil = import_module("psutil")
        if not (7, 2) <= psutil.version_info < (8,):
            raise ValueError("psutil >=7.2,<8 required")
        binary = worker_path()
        info = binary.stat()
        _verify_binary(binary, (info.st_ino, info.st_mtime_ns, info.st_size))
        if sys.platform == "linux":
            os.close(os.pidfd_open(os.getpid()))
            if not hasattr(signal, "pidfd_send_signal"):
                raise ValueError("pidfd_send_signal unavailable")
    except (ImportError, OSError, AttributeError, ValueError, subprocess.SubprocessError) as exc:
        raise ConfigError(
            f"PTC requires Monty 1.7.0 and its managed worker. Install ouro-agent[ptc]. {exc}"
        ) from exc


async def finish_operation(
    operation: Awaitable[Any], interrupt: Callable[[], bool] | None = None
) -> Any:
    """Let Monty finish its protocol I/O and reap, even through repeated caller cancellation."""
    pending = asyncio.ensure_future(operation)
    try:
        await asyncio.wait((pending,))
    except asyncio.CancelledError:
        # Cancel only the observer. Interrupt once, then let Monty consume the exit status.
        interrupted = False
        try:
            if interrupt and not pending.done():
                interrupted = interrupt()
        finally:
            while not pending.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.wait((pending,))
            error = pending.exception()
        if error and not (
            interrupted
            and isinstance(error, import_module("pydantic_monty").MontyCrashedError)
            and not error.timed_out
        ):
            raise error from None
        raise
    return pending.result()


@asynccontextmanager
async def managed_session(
    submitted_at: datetime,
    on_open: Callable[[Any], Awaitable[None]] | None = None,
) -> AsyncIterator[tuple[Any, Any, Callable[[Awaitable[Any]], Awaitable[Any]]]]:
    monty = import_module("pydantic_monty")
    psutil = import_module("psutil")
    stack = AsyncExitStack()

    async def open_session():
        pool = await stack.enter_async_context(
            monty.AsyncMonty(
                binary_path=worker_path(),
                min_processes=0,
                max_processes=1,
            )
        )
        # Both inputs must be identical when rebuilding the original tool requests.
        policy = {"datetime": submitted_at, "random_start": {"seed": submitted_at.isoformat()}}
        session = await stack.enter_async_context(pool.checkout(os_policy=policy))
        pid = session.worker_pid
        if type(pid) is not int or pid <= 0 or pid == os.getpid():
            raise ConfigError("PTC requires a dedicated Monty worker")
        worker = psutil.Process(pid)
        if worker.ppid() != os.getpid():
            raise ConfigError("PTC cannot verify worker ownership")
        fd = -1
        if sys.platform == "linux":
            fd = os.pidfd_open(pid)
            stack.callback(os.close, fd)

        def interrupt():
            try:
                if not worker.is_running() or worker.ppid() != os.getpid():
                    return False
                if sys.platform == "linux":
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                else:
                    worker.kill()  # psutil also checks the original process creation time.
                return True
            except ProcessLookupError, psutil.NoSuchProcess:
                return False

        if on_open:
            await on_open(worker)
        return session, worker, lambda op: finish_operation(op, interrupt)

    try:
        yield await finish_operation(open_session())
    finally:
        await finish_operation(stack.aclose())


def program_body(code: str) -> tuple[str, int]:
    first = next((s for s in code.splitlines() if s.strip() and not s.lstrip().startswith("#")), "")
    indent = first[: len(first) - len(first.lstrip())]
    if not indent:
        return code, 0
    # Monty only returns a bare final expression at module level. Dedent code
    # lines, leaving the contents of multiline string tokens untouched.
    lines = code.split("\n")
    start = True
    with suppress(tokenize.TokenError, SyntaxError):  # Let Monty report syntax errors.
        for token in tokenize.generate_tokens(StringIO(code).readline):
            row = token.start[0] - 1
            if start and row < len(lines):
                lines[row] = lines[row].removeprefix(indent)
            start = token.type in (tokenize.NEWLINE, tokenize.NL)
    return "\n".join(lines), len(indent)


class MontyRuntime:
    def __init__(self, *, max_output_chars: int | None = None) -> None:
        require_runtime()
        self._monty = import_module("pydantic_monty")
        self._stack = AsyncExitStack()
        self._pending: Any = None
        self._output = StringIO()
        self._max_output_chars = max_output_chars
        self._advance: Callable[[Awaitable[Any]], Awaitable[Any]]

    def _print(self, stream: str, text: str) -> None:
        if self._max_output_chars is not None:
            # Retain one extra character to detect truncation across print callbacks.
            text = text[: self._max_output_chars + 1 - self._output.tell()]
        self._output.write(text)

    async def start(
        self, code: str, submitted_at: datetime, replay_steps: int = 0
    ) -> ToolRequest | ProgramCompleted:
        try:
            session, _, self._advance = await self._stack.enter_async_context(
                managed_session(submitted_at)
            )
        except ConfigError:
            raise
        except Exception as exc:
            raise ConfigError(
                f"Cannot start the managed Monty worker ({type(exc).__name__})."
            ) from exc
        self._body, self._indent = program_body(code)
        self._replay_steps = replay_steps
        return await self._event(session.feed_start(self._body, print_callback=self._print))

    async def resume(self, result: JsonObject) -> ToolRequest | ProgramCompleted:
        return await self._event(self._pending.resume({"return_value": result}))

    def _line(self, event: Any) -> int:
        # Monty's offsets count UTF-8 bytes.
        return 1 + self._body.encode().count(b"\n", 0, event.position.start)

    def _denied(self, event: Any) -> ProgramError:
        operation = f"{event.function_name}()"
        match event.function_name:
            case "__import__":
                hint = "Use a regular import statement, e.g. import re."
            case "open" | "Path.read_text" | "Path.write_text":
                hint = "Use call() with Read or Write if available."
            case "Path.iterdir":
                operation = "Directory listing with os.listdir() or Path.iterdir()"
                hint = "Use call() with Glob if available."
            case _:
                hint = "Use call() with an available tool for external operations."
        return ProgramError(
            "sandbox_denied", f"{operation} is unavailable at line {self._line(event)}. {hint}"
        )

    def _runtime_error(self, exc: Any) -> ProgramError:
        error = exc.exception()
        message = type(error).__name__
        if frames := exc.traceback():
            frame = frames[-1]
            message += f" at line {frame.line}, column {frame.column + self._indent}"
            # A program can raise any exception with a child tool's output as its message.
            # Show parser diagnostics and identify names from submitted code only.
            source = (frame.source_line or "")[frame.column - 1 : frame.end_column - 1]
            if isinstance(error, SyntaxError) and frame.function_name is None:
                message += f". {exc.display('msg')}"
            elif isinstance(error, NameError) and source.isidentifier():
                message += f". {source!r} is not defined"
            elif isinstance(error, ImportError) and source.startswith(("import ", "from ")):
                message += f". {exc.display('msg')}"
            elif isinstance(error, KeyError):
                message += ". Check the key or use dict.get() for optional fields"
            elif isinstance(error, AttributeError) and self._pending is not None:
                # Monty reports the last column relative to the last line of the expression.
                last = (frame.source_line or "").rsplit("\n", 1)[-1][: frame.end_column - 1]
                field = last.rpartition(".")[2].strip()
                keys = ("content", "is_error", "structured", "resources", "output_truncated")
                if field in keys and error.args == (f"'dict' object has no attribute '{field}'",):
                    message += f'. call() returns a Python dict. Use r["{field}"] for this key'
        return ProgramError("runtime_error", message + ".")

    async def _event(self, operation: Awaitable[Any]) -> ToolRequest | ProgramCompleted:
        monty = self._monty
        try:
            event = await self._advance(operation)
            while not isinstance(event, monty.MontyComplete):
                if isinstance(event, monty.AsyncNameLookupSnapshot):
                    # Let Python handle undefined names and unavailable imports in try/except.
                    event = await self._advance(event.resume())
                elif not isinstance(event, monty.AsyncFunctionSnapshot):
                    raise ProgramError(
                        "sandbox_denied",
                        f"Cannot await an external future at line {self._line(event)}.",
                    )
                elif event.is_os_function and event.function_name == "import":
                    event = await self._advance(event.resume_not_handled())
                elif event.is_os_function and event.function_name in (
                    "system.sleep",
                    "system.async_sleep",
                ):
                    if not self._replay_steps:
                        await asyncio.sleep(event.args[0])
                    event = await self._advance(event.resume({"return_value": None}))
                elif (
                    not event.is_os_function
                    and event.function_name == "call"
                    and event.object_id is None
                ):
                    return self._suspend(event)
                else:
                    raise self._denied(event)
        except monty.MontyConfigurationError as exc:
            raise ConfigError("Monty rejected the worker configuration.") from exc
        except (monty.MontySyntaxError, monty.MontyRuntimeError) as exc:
            raise self._runtime_error(exc) from None
        output = event.output
        if output is None and self._output.tell():
            output = self._output.getvalue()
            limit = self._max_output_chars
            if limit is not None and len(output) > limit:
                marker = "\n...[tool output truncated]"[:limit]
                output = output[: limit - len(marker)] + marker
        return ProgramCompleted(output)

    def _suspend(self, event: Any) -> ToolRequest:
        args, kwargs = event.args, event.kwargs
        # A positional tool name leaves "name" available as a tool argument.
        if not args and "name" in kwargs:
            args = (kwargs.pop("name"),)
        if len(args) == 2 and not kwargs:
            request = ToolRequest(args[0], args[1])
        elif len(args) == 1:
            request = ToolRequest(
                args[0], kwargs["arguments"] if kwargs.keys() == {"arguments"} else kwargs
            )
        else:
            raise ProgramError(
                "invalid_request",
                f"Invalid call() at line {self._line(event)}. Use call(name), "
                "call(name, arguments) or call(name, **kwargs).",
            )
        if self._replay_steps:
            self._replay_steps -= 1
        self._pending = event
        return request

    async def aclose(self) -> None:
        self._pending = None
        await self._stack.aclose()
