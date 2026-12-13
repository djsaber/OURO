"""The default agent loop and the native decision interface it drives."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from .tool import ToolCallRecord, ToolOutcomeRecord
from .values import Json


class ModelOutputRejected(ValueError):
    """The model output was rejected before its tools could run."""


@dataclass(frozen=True, slots=True)
class DriverResponse:
    response_id: str
    text: str
    tool_calls: tuple[ToolCallRecord, ...] = ()


@dataclass(frozen=True, slots=True)
class DriverToolResult:
    suspended: bool
    results: tuple[ToolOutcomeRecord, ...] = ()


@dataclass(frozen=True, slots=True)
class DriverResume:
    checkpoint: Json
    results: tuple[ToolOutcomeRecord, ...]


@dataclass(frozen=True, slots=True)
class DriverFinished:
    text: str
    response_id: str | None = None


@dataclass(frozen=True, slots=True)
class DriverSuspended:
    """Control returned to the host at a durable checkpoint."""


class RunDriverContext(Protocol):
    async def request_model(
        self, *, prompt: str = "", tools: tuple[str, ...] | None = None
    ) -> DriverResponse: ...
    async def execute_model_tools(
        self, response_id: str, *, checkpoint: Json
    ) -> DriverToolResult: ...
    async def execute_tools(
        self, calls: tuple[ToolCallRecord, ...], *, checkpoint: Json
    ) -> DriverToolResult: ...


type RunDriver = Callable[
    [RunDriverContext, DriverResume | None], Awaitable[DriverFinished | DriverSuspended]
]


class InnerAgentLoop:
    def __init__(self, may_finish: Callable[[str], Awaitable[bool]]) -> None:
        self.may_finish = may_finish

    async def __call__(
        self, context: RunDriverContext, resume: DriverResume | None
    ) -> DriverFinished | DriverSuspended:
        while True:
            try:
                response = await context.request_model()
            except ModelOutputRejected:
                continue
            if response.tool_calls:
                result = await context.execute_model_tools(response.response_id, checkpoint="turn")
                if result.suspended:
                    return DriverSuspended()
                continue
            if await self.may_finish(response.response_id):
                return DriverFinished(response.text, response_id=response.response_id)
