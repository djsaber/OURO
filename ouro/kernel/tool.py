import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from math import isfinite
from typing import Any, Literal

from .errors import ConflictError
from .permissions import ToolPermissionControl
from .run import SuspendReason
from .values import Json, JsonObject

ToolExecutionMode = Literal["sequential", "parallel"]

ToolBatchBehavior = Literal["compatible", "exclusive"]

ToolEffect = Literal["read_only", "state_changing", "unknown"]

type CallStatus = Literal[
    "ready",
    "running",
    "waiting_approval",
    "waiting_user",
    "waiting_child",
    "completed",
    "failed",
    "aborted",
    "unknown_outcome",
]


@dataclass(frozen=True, slots=True)
class ToolCallRecord:
    batch_id: str
    tool_call_id: str
    seq: int
    tool_name: str
    arguments: JsonObject = field(default_factory=dict)
    status: CallStatus = "ready"
    attempt: int = 1
    interaction: JsonObject | None = None
    started_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ToolOutcomeRecord:
    batch_id: str
    tool_call_id: str
    attempt: int
    result: JsonObject
    is_error: bool = False
    control: JsonObject | None = None


@dataclass(frozen=True, slots=True)
class ToolBatchView:
    calls: tuple[ToolCallRecord, ...]
    outcomes: tuple[ToolOutcomeRecord, ...]

    def recovery_state(
        self, call: ToolCallRecord
    ) -> Literal["unstarted", "unknown_outcome", "observed"]:
        if any(
            (o.batch_id, o.tool_call_id, o.attempt)
            == (call.batch_id, call.tool_call_id, call.attempt)
            for o in self.outcomes
        ):
            return "observed"
        return "unknown_outcome" if call.started_at is not None else "unstarted"


def primary_tool_wait(statuses: Iterable[CallStatus]) -> SuspendReason | None:
    pending = set(statuses)
    if "waiting_approval" in pending:
        return "approval"
    if "waiting_child" in pending:
        return "child_wait"
    if "waiting_user" in pending:
        return "user_input"
    return None


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    name: str
    description: str
    parameters_schema: JsonObject = field(default_factory=dict)
    result_schema: JsonObject = field(default_factory=dict)
    effect: ToolEffect = "unknown"
    permission_mode: Literal["auto", "approval", "deny"] = "auto"
    batch_behavior: ToolBatchBehavior = "compatible"
    resumable: bool = False
    identity: str | None = None
    supports_unattended: bool = False
    source: str = "builtin"
    owner_id: str | None = None
    display_name: str | None = None
    permission_control: ToolPermissionControl = "host"

    def __post_init__(self) -> None:
        if self.permission_control == "tool" and self.permission_mode == "approval":
            raise ValueError("tool-controlled permission must be auto or deny")

    @property
    def binding(self) -> JsonObject:
        return {
            "identity": self.identity or self.name,
            "effect": self.effect,
            "source": self.source,
            "batch_behavior": self.batch_behavior,
        }


def validate_call_transition(
    call: ToolCallRecord, previous: ToolCallRecord | None, outcome_status: str | None
) -> None:
    if (
        call.status in {"completed", "failed"}
        and (previous is None or previous.status != call.status)
        and outcome_status != call.status
    ):
        raise ConflictError("terminal call requires its outcome")
    if previous:
        if (previous.seq, previous.tool_name) != (call.seq, call.tool_name):
            raise ConflictError("tool call identity changed")
        if (
            previous.status in {"completed", "failed", "aborted", "unknown_outcome"}
            and previous.status != call.status
        ):
            raise ConflictError("tool call already settled")
        if previous.arguments != call.arguments and (
            previous.started_at is not None or previous.status not in {"ready", "waiting_approval"}
        ):
            raise ConflictError("tool arguments changed outside approval")
    started = previous.started_at if previous else None
    if started and (call.status == "ready" or call.started_at not in (None, started)):
        raise ConflictError("tool attempt already started")
    if call.status == "unknown_outcome" and not started:
        raise ConflictError("an unknown tool outcome requires a durable start")
    if call.status == "running" and not (started or call.started_at):
        raise ConflictError("running tool requires a durable start")


def validate_attempt(attempt: int, previous_attempt: int | None, failed: bool) -> None:
    if attempt != 1 + (previous_attempt or 0) or previous_attempt is not None and not failed:
        raise ConflictError("a retry requires a settled failed attempt")


class ToolArgumentValueError(ValueError):
    """A JSON value the tool argument format cannot represent."""


def parse_tool_arguments(raw: str) -> Json:
    """Decode argument JSON without dropping duplicate keys or changing numeric values."""

    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = {}
        for key, value in pairs:
            if key in result:
                raise ToolArgumentValueError(f"JSON field {key!r} occurs more than once.")
            result[key] = value
        return result

    def finite_number(text: str) -> float:
        value = float(text)
        if not isfinite(value):
            raise ToolArgumentValueError("JSON numbers must be finite and within range.")
        return value

    return json.loads(
        raw,
        object_pairs_hook=unique_object,
        parse_float=finite_number,
        parse_constant=finite_number,
    )
