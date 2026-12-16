"""Isolated Monty protocol. The host owns the child until the OS reports its exit."""

import asyncio
import os
import signal
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from functools import lru_cache
from importlib import import_module
from importlib.metadata import distribution, version
from pathlib import Path
from typing import Any

from ouro.kernel.errors import ConfigError
from ouro.kernel.ports.tools import ProgramCompleted, ProgramLimits, ToolRequest
from ouro.kernel.program import ProgramError
from ouro.kernel.values import JsonObject

POLICY = {
    "datetime": "call_host",
    "random_start": "call_host",
    "sleep": "call_host",
    "process_time": "zero",
}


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
    limits: dict[str, Any],
    on_open: Callable[[Any], Awaitable[None]] | None = None,
    *,
    clock: str = "wall",
    timeout: float = 2.0,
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
                request_timeout=timeout,
                execution_clock=clock,
            )
        )
        session = await stack.enter_async_context(pool.checkout(os_policy=POLICY, limits=limits))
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


def worker_limits(limits: ProgramLimits) -> dict[str, int | float]:
    return {
        "max_memory": limits.heap_bytes,
        "max_recursion_depth": limits.call_depth,
        "max_feed_duration_secs": limits.execution_ms / 1000,
        "max_turn_duration_secs": limits.segment_ms / 1000,
        "max_suspensions": limits.steps,
        "max_total_sleep_secs": 0,
    }


def program_body(code: str) -> tuple[str, int]:
    # Monty accepts top-level returns. Preserve every byte of multiline literals.
    # An indented body needs a suite. Discard any bare final expression.
    first = next((s for s in code.splitlines() if s.strip() and not s.lstrip().startswith("#")), "")
    prefix = "if True:\n" if first[:1].isspace() else ""
    return prefix + code + "\nNone", int(bool(prefix))


class MontyRuntime:
    def __init__(self) -> None:
        require_runtime()
        self._monty = import_module("pydantic_monty")
        self._stack = AsyncExitStack()
        self._pending: Any = None
        self._advance: Callable[[Awaitable[Any]], Awaitable[Any]]

    async def start(self, code: str, limits: ProgramLimits) -> ToolRequest | ProgramCompleted:
        try:
            session, _, self._advance = await self._stack.enter_async_context(
                managed_session(worker_limits(limits))
            )
        except ConfigError:
            raise
        except Exception as exc:
            raise ConfigError(
                f"Cannot start the managed Monty worker ({type(exc).__name__})."
            ) from exc
        body, self._offset = program_body(code)
        self._steps = limits.steps
        return await self._event(session.feed_start(body, print_callback=lambda *_: None))

    async def resume(self, result: JsonObject) -> ToolRequest | ProgramCompleted:
        return await self._event(self._pending.resume({"return_value": result}))

    async def _event(self, operation: Awaitable[Any]) -> ToolRequest | ProgramCompleted:
        monty = self._monty
        try:
            event = await self._advance(operation)
        except monty.MontyConfigurationError as exc:
            raise ConfigError("Monty rejected the worker configuration.") from exc
        except (monty.MontySyntaxError, monty.MontyRuntimeError) as exc:
            frames = exc.traceback()
            location = f" at line {max(1, frames[-1].line - self._offset)}" if frames else ""
            if isinstance(exc.exception(), RuntimeError) and exc.display("msg").startswith(
                "suspension limit "
            ):
                raise ProgramError(
                    "step_limit", f"Program exceeds {self._steps} steps{location}."
                ) from None
            raise ProgramError(
                "runtime_error", f"{type(exc.exception()).__name__}{location}."
            ) from None
        if isinstance(event, monty.MontyComplete):
            return ProgramCompleted(event.output)
        if (
            isinstance(event, monty.AsyncFunctionSnapshot)
            and not event.is_os_function
            and event.function_name == "call"
            and event.object_id is None
            and not event.kwargs
            and len(event.args) == 2
        ):
            self._pending = event
            return ToolRequest(*event.args)
        raise ProgramError("sandbox_denied", "Only call(name, arguments) may access the host.")

    async def aclose(self) -> None:
        self._pending = None
        await self._stack.aclose()
