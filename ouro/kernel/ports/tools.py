from dataclasses import dataclass
from typing import Literal, Protocol

from ..session import SessionSnapshot
from ..tool import ToolCallRecord, ToolDefinition, ToolOutcomeRecord
from ..values import JsonObject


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
