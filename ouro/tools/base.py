from __future__ import annotations

import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from inspect import signature
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, JsonValue

from ouro.kernel.cancellation import invoke_owned_callback
from ouro.kernel.content import ContentPart, content_parts, content_text
from ouro.kernel.errors import UnknownToolOutcome
from ouro.kernel.tool import FileScope, ToolBatchBehavior, ToolEffect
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
    "FileScope",
    "Tool",
    "ToolDefinition",
    "ToolBatchBehavior",
    "ToolEffect",
    "ToolExecutionAborted",
    "ToolExecutionContext",
    "ToolExecutionInterrupted",
    "ToolInputRequest",
    "ToolInvocation",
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
    """The tool was dispatched but its outcome could not be confirmed."""


@dataclass
class ToolExecutionContext:
    cancel_event: threading.Event = field(default_factory=threading.Event)
    abort_reason: str = "Tool execution aborted"
    poll_interval: float = 0.05
    workspace: str | Path | None = None
    max_output_chars: int | None = DEFAULT_PROCESS_OUTPUT_LIMIT
    max_output_media_chars: int = 20 * 1024 * 1024
    file_scope: FileScope | None = None

    @property
    def is_aborted(self) -> bool:
        return self.cancel_event.is_set()

    def cancel(self, reason: str | None = None) -> None:
        if reason is not None:
            self.abort_reason = reason
        self.cancel_event.set()

    def raise_if_aborted(self) -> None:
        if self.cancel_event.is_set():
            raise ToolExecutionAborted(self.abort_reason)

    def resolve_path(self, path: str) -> Path:
        """Resolve absolute and workspace-relative paths in the host filesystem."""

        scope = self.file_scope
        if scope is not None and scope.resolved_paths is not None:
            return Path(scope.resolved_paths[scope.paths.index(path)])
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
                cancel_event=self.cancel_event,
                abort_reason=self.abort_reason,
                max_output_chars=self.max_output_chars or DEFAULT_PROCESS_OUTPUT_LIMIT,
                poll_interval=self.poll_interval,
                on_output=on_output,
            )
        except ProcessAborted as exc:
            reason = self.abort_reason if self.is_aborted else exc.reason
            raise ToolExecutionAborted(reason) from exc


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
    unattended_reply: str | None = None
    describe_file_scope: Callable[[JsonObject], FileScope | None] | None = None

    def __post_init__(self) -> None:
        if self.describe_file_scope is not None and self.definition.source == "mcp":
            raise ValueError("MCP tools cannot declare a local file scope")
        for name, handler, arity in (
            ("handler", self.handler, 2),
            ("resume_handler", self.resume_handler, 4),
            ("describe_file_scope", self.describe_file_scope, 1),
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
    ) -> ToolExecutionResult:
        context = context or ToolExecutionContext()
        return await invoke_owned_callback(
            self.handler, invocation, context, on_cancel=context.cancel
        )

    async def resume(
        self,
        invocation: ToolInvocation,
        resolution: ToolInputResolution,
        *,
        request: ToolInputRequest,
        context: ToolExecutionContext | None = None,
    ) -> ToolExecutionResult:
        if self.resume_handler is None:
            raise RuntimeError(f"tool does not support resume: {self.definition.name}")
        context = context or ToolExecutionContext()
        return await invoke_owned_callback(
            self.resume_handler,
            invocation,
            resolution,
            request,
            context,
            on_cancel=context.cancel,
        )
