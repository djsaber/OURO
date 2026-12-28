from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from ..permissions import AuthorizationRequirement
from ..session import SessionSnapshot
from ..tool import FileScope, ToolCallRecord, ToolDefinition, ToolOutcomeRecord
from ..values import JsonObject


@dataclass(frozen=True, slots=True)
class ToolRequest:
    name: str
    arguments: JsonObject


@dataclass(frozen=True, slots=True)
class ProgramCompleted:
    value: object


class ProgramRuntime(Protocol):
    """A single execution scope. No tools or storage cross this boundary."""

    async def start(
        self, code: str, submitted_at: datetime, replay_steps: int
    ) -> ToolRequest | ProgramCompleted: ...
    async def resume(self, result: JsonObject) -> ToolRequest | ProgramCompleted: ...
    async def aclose(self) -> None: ...


@dataclass(frozen=True, slots=True)
class ToolWait:
    status: Literal["waiting_child", "waiting_user"]
    interaction: JsonObject
    unattended_reply: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedToolCall:
    requirement: AuthorizationRequirement
    file_scope: FileScope | None
    invoke: Callable[[ToolCallRecord, JsonObject | None], Awaitable[ToolOutcomeRecord | ToolWait]]


class ToolRuntimePort(Protocol):
    def authorize(
        self,
        session: SessionSnapshot,
        call: ToolCallRecord,
        definition: ToolDefinition,
    ) -> ResolvedToolCall | None: ...
