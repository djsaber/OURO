from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from inspect import signature
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, JsonValue

from ouro.kernel.cancellation import (
    AbortSignal,
    CallbackCancelled,
    invoke_owned_callback,
    settle_owned_tasks,
)
from ouro.kernel.content import ContentPart, content_parts, content_text
from ouro.kernel.errors import UnknownToolOutcome
from ouro.kernel.permissions import PermissionMode, ToolPermissionControl
from ouro.kernel.tool import ToolBatchBehavior, ToolEffect
from ouro.kernel.tool import ToolDefinition as CapabilityDefinition
from ouro.kernel.values import JsonObject, new_id
from ouro.local.processes.commands import (
    DEFAULT_PROCESS_OUTPUT_LIMIT,
    ProcessAborted,
    ProcessResult,
    run_process,
)
from ouro.serialization import OuroModel, ToolSource, WireToolContent
from ouro.serialization.interactions import ToolInputResolution

__all__ = [
    "PermissionMode",
    "Tool",
    "ToolDefinition",
    "ToolBatchBehavior",
    "ToolEffect",
    "ToolExecutionAborted",
    "ToolExecutionContext",
    "ToolExecutionInterrupted",
    "ToolInputRequest",
    "ToolInvocation",
    "ToolPermissionControl",
    "ProcessResult",
    "ToolResult",
    "ToolSource",
]


@dataclass(frozen=True, slots=True)
class ToolDefinition(CapabilityDefinition):
    """Native discovery attributes used by the tool and MCP adapters."""

    metadata: dict[str, Any] = field(default_factory=dict)
    execution_variant: str | None = None

    @property
    def binding(self) -> JsonObject:
        binding = super(ToolDefinition, self).binding
        if self.execution_variant is not None:
            binding["execution_variant"] = self.execution_variant
        return binding


class ToolInvocation(OuroModel):
    session_id: str
    run_id: str
    tool_name: str
    tool_call_id: str = Field(default_factory=lambda: new_id("tool"))
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolResult(OuroModel):
    tool_call_id: str
    tool_name: str
    is_error: bool = False
    content: WireToolContent = ""
    structured: dict[str, Any] = Field(default_factory=dict)
    resource_refs: list[str] = Field(default_factory=list)
    started_at: datetime | None = None
    ended_at: datetime | None = None
    exit_code: int | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @property
    def text_content(self) -> str:
        return content_text(self.content)

    @property
    def content_blocks(self) -> list[ContentPart]:
        return content_parts(self.content)


class ToolInputRequest(OuroModel):
    data: JsonValue


class ToolExecutionAborted(Exception):
    def __init__(self, reason: str = "Tool execution aborted") -> None:
        super().__init__(reason)
        self.reason = reason


class ToolExecutionInterrupted(UnknownToolOutcome):
    def __init__(
        self, reason: str, *, result: object = None, propagate_cancel: bool = False
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.result = result
        self.propagate_cancel = propagate_cancel


@dataclass
class ToolExecutionContext:
    signal: AbortSignal | None = None
    poll_interval: float = 0.05
    workspace: str | Path | None = None
    max_output_chars: int | None = DEFAULT_PROCESS_OUTPUT_LIMIT
    max_output_media_chars: int = 20 * 1024 * 1024

    @property
    def is_aborted(self) -> bool:
        return self.signal.is_aborted() if self.signal is not None else False

    @property
    def abort_reason(self) -> str:
        return self.signal.reason if self.signal is not None else "Tool execution aborted"

    def raise_if_aborted(self) -> None:
        if self.is_aborted:
            raise ToolExecutionAborted(self.abort_reason)

    async def invoke_owned[T](
        self,
        invoke: Callable[[], Coroutine[Any, Any, T]],
    ) -> T:
        """Own one tool task until completion or a fully-observed cancellation outcome."""

        self.raise_if_aborted()
        signal = self.signal
        execution = asyncio.create_task(invoke())
        abort_waiter = (
            asyncio.create_task(signal.wait())
            if signal is not None
            else None
        )
        try:
            if abort_waiter is None:
                await asyncio.wait((execution,))
                return execution.result()
            done, _ = await asyncio.wait(
                (execution, abort_waiter),
                return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            execution.cancel()
            if abort_waiter is not None:
                abort_waiter.cancel()
            await settle_owned_tasks(
                execution, *([abort_waiter] if abort_waiter is not None else [])
            )
            raise ToolExecutionInterrupted(
                self.abort_reason,
                result=_cancelled_result(execution),
                propagate_cancel=True,
            ) from None
        except ToolExecutionAborted as exc:
            raise ToolExecutionInterrupted(exc.reason) from None

        if abort_waiter in done:
            execution.cancel()
            interrupted = await settle_owned_tasks(execution)
            result = _cancelled_result(execution)
            raise ToolExecutionInterrupted(
                self.abort_reason,
                result=result,
                propagate_cancel=interrupted,
            )

        abort_waiter.cancel()
        if await settle_owned_tasks(abort_waiter):
            raise ToolExecutionInterrupted(
                self.abort_reason,
                result=_cancelled_result(execution),
                propagate_cancel=True,
            )
        try:
            return execution.result()
        except ToolExecutionAborted as exc:
            raise ToolExecutionInterrupted(exc.reason) from None

    async def sleep(self, seconds: float) -> None:
        deadline = asyncio.get_running_loop().time() + seconds
        while True:
            self.raise_if_aborted()
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return
            await asyncio.sleep(min(self.poll_interval, remaining))

    def resolve_path(self, path: str) -> Path:
        """Resolve absolute and workspace-relative paths in the host filesystem."""

        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = (self._resolved_workspace() or Path.cwd()) / candidate
        return candidate.resolve(strict=False)

    def resolve_working_directory(self, cwd: str | None) -> Path | None:
        resolved: Path | None
        if cwd is not None:
            resolved = self.resolve_path(cwd)
        elif self.workspace is not None:
            resolved = self._resolved_workspace()
        else:
            resolved = None
        if resolved is not None and not resolved.is_dir():
            raise NotADirectoryError(f"working directory is not a directory: {resolved}")
        return resolved

    def _resolved_workspace(self) -> Path | None:
        if self.workspace is None:
            return None
        return Path(self.workspace).expanduser().resolve(strict=False)

    async def run_shell(
        self,
        command: str,
        *,
        cwd: str | Path | None = None,
        timeout_seconds: float = 30.0,
    ) -> ProcessResult:
        return await self._run_process(
            (command,), shell=True, cwd=cwd, timeout_seconds=timeout_seconds
        )

    async def run_process(
        self,
        arguments: Sequence[str],
        *,
        cwd: str | Path | None = None,
        timeout_seconds: float = 30.0,
        environment: Mapping[str, str] | None = None,
        on_output: Callable[[Literal["stdout", "stderr"], bytes], Awaitable[None]] | None = None,
    ) -> ProcessResult:
        return await self._run_process(
            arguments,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
            environment=environment,
            on_output=on_output,
        )

    async def _run_process(
        self,
        arguments: Sequence[str],
        *,
        cwd: str | Path | None,
        timeout_seconds: float,
        shell: bool = False,
        environment: Mapping[str, str] | None = None,
        on_output: Callable[[Literal["stdout", "stderr"], bytes], Awaitable[None]] | None = None,
    ) -> ProcessResult:
        self.raise_if_aborted()
        try:
            return await run_process(
                arguments,
                shell=shell,
                cwd=cwd,
                environment=environment,
                timeout_seconds=timeout_seconds,
                signal=self.signal,
                max_output_chars=self.max_output_chars or DEFAULT_PROCESS_OUTPUT_LIMIT,
                poll_interval=self.poll_interval,
                on_output=on_output,
            )
        except ProcessAborted as exc:
            raise ToolExecutionAborted(exc.reason) from exc


def _cancelled_result(execution: asyncio.Task[object]) -> object:
    if execution.cancelled():
        return None
    try:
        return execution.result()
    except CallbackCancelled as exc:
        return exc.result
    except Exception:
        return None


ToolExecutionResult = ToolResult | ToolInputRequest
ToolHandler = Callable[
    [ToolInvocation, ToolExecutionContext], ToolExecutionResult | Awaitable[ToolExecutionResult]
]
ToolResumeHandler = Callable[
    [ToolInvocation, ToolInputResolution, ToolInputRequest, ToolExecutionContext],
    ToolExecutionResult | Awaitable[ToolExecutionResult],
]


@dataclass(frozen=True, slots=True)
class Tool:
    definition: ToolDefinition
    handler: ToolHandler
    resume_handler: ToolResumeHandler | None = None

    def __post_init__(self) -> None:
        for name, handler, arity in (
            ("handler", self.handler, 2),
            ("resume_handler", self.resume_handler, 4),
        ):
            if handler is not None:
                try:
                    signature(handler).bind(*([None] * arity))
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"invalid {name} signature: {exc}") from exc

    async def execute(
        self,
        invocation: ToolInvocation,
        *,
        context: ToolExecutionContext | None = None,
        signal: AbortSignal | None = None,
    ) -> ToolExecutionResult:
        context = context or ToolExecutionContext(signal=signal)
        return await invoke_owned_callback(self.handler, invocation, context)

    async def resume(
        self,
        invocation: ToolInvocation,
        resolution: ToolInputResolution,
        *,
        request: ToolInputRequest,
        context: ToolExecutionContext | None = None,
        signal: AbortSignal | None = None,
    ) -> ToolExecutionResult:
        if self.resume_handler is None:
            raise RuntimeError(f"tool does not support resume: {self.definition.name}")
        context = context or ToolExecutionContext(signal=signal)
        return await invoke_owned_callback(
            self.resume_handler, invocation, resolution, request, context
        )
