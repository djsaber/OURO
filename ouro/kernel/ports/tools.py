from dataclasses import dataclass
from typing import Literal, Protocol

from ..session import SessionSnapshot
from ..tool import ToolCallRecord, ToolDefinition, ToolOutcomeRecord
from ..values import JsonObject


@dataclass(frozen=True, slots=True)
class ProgramLimits:
    heap_bytes: int = 16 * 1024**2
    call_depth: int = 64
    execution_ms: int = 1000
    segment_ms: int = 250
    steps: int = 32


@dataclass(frozen=True, slots=True)
class ToolRequest:
    name: str
    arguments: JsonObject


@dataclass(frozen=True, slots=True)
class ProgramCompleted:
    value: object


class ProgramRuntime(Protocol):
    """A single execution scope. No tools or storage cross this boundary."""

    async def start(self, code: str, limits: ProgramLimits) -> ToolRequest | ProgramCompleted: ...
    async def resume(self, result: JsonObject) -> ToolRequest | ProgramCompleted: ...
    async def aclose(self) -> None: ...


@dataclass(frozen=True, slots=True)
class ToolWait:
    status: Literal["waiting_child", "waiting_user"]
    interaction: JsonObject


class ToolRuntimePort(Protocol):
    def permission(
        self, session: SessionSnapshot, call: ToolCallRecord, definition: ToolDefinition
    ) -> Literal["auto", "approval", "deny"]: ...
    async def invoke(
        self, session: SessionSnapshot, call: ToolCallRecord, *, answer: JsonObject | None
    ) -> ToolOutcomeRecord | ToolWait: ...
