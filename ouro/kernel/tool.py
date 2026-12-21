import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from math import isfinite
from typing import Any, Literal

from .errors import ConflictError
from .permissions import ToolPermissionControl
from .run import SuspendReason
from .values import Json, JsonObject, new_id, now

ToolExecutionMode = Literal["sequential", "parallel"]

ToolBatchBehavior = Literal["serial", "parallel", "exclusive"]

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

    @property
    def host(self) -> JsonObject:
        value = (self.interaction or {}).get("_host")
        return value if isinstance(value, dict) else {}

    @property
    def public_interaction(self) -> JsonObject | None:
        return {
            k: v
            for k, v in (self.interaction or {}).items()
            if k in {"request", "question", "delegation_id", "owner_activation_id"}
        } or None

    @property
    def wait_id(self) -> str | None:
        value = self.host.get("wait_id")
        return value if isinstance(value, str) else None

    @property
    def key(self) -> tuple[str, str, int]:
        return self.batch_id, self.tool_call_id, self.attempt

    def with_host(self, **facts: Json) -> ToolCallRecord:
        host: JsonObject = {"submission_id": self.batch_id}
        return replace(
            self, interaction=(self.interaction or {}) | {"_host": host | self.host | facts}
        )

    @property
    def binding(self) -> JsonObject | None:
        binding = (self.interaction or {}).get("binding")
        return binding if isinstance(binding, dict) else None

    def edited(self, arguments: JsonObject) -> ToolCallRecord:
        """Replay compares the original request even after multiple edits."""
        call = self.with_host(
            original_arguments=self.host.get("original_arguments", self.arguments)
        )
        return replace(call, arguments=arguments)

    def start(self, at: datetime | None = None) -> ToolCallRecord:
        """Resuming an existing attempt keeps its original start."""
        return replace(self, status="running", started_at=self.started_at or at or now())

    @property
    def was_dispatched(self) -> bool:
        """A program measures elapsed time while only its steps enter tool handlers."""
        return self.started_at is not None and self.host.get("program_parent") is not True

    def timed_result(self, result: JsonObject) -> JsonObject:
        """Preserve the tool's finish time when it supplied one."""
        if self.started_at is None or result.get("ended_at") is not None:
            return result
        return {**result, "ended_at": now().isoformat()}

    def outcome(self, result: JsonObject, is_error: bool = False) -> ToolOutcomeRecord:
        return ToolOutcomeRecord(*self.key, self.timed_result(result), is_error)

    def wait(self, status: CallStatus, action: str, data: JsonObject) -> ToolCallRecord:
        wait_id = None if status == "waiting_child" else new_id("wait")
        call = self.with_host(wait_id=wait_id, action=action)
        interaction = (call.interaction or {}).copy()
        if status != "waiting_approval":
            for key in ("request", "question", "delegation_id", "owner_activation_id"):
                interaction.pop(key, None)
        return replace(call, status=status, interaction=interaction | data)

    def unavailable(self, hint: str | None = None) -> ToolCallRecord:
        return self.failure("unavailable", hint or f"unknown tool: {self.tool_name}")

    def failure(self, code: str, message: str, *, uncertain: bool = False) -> ToolCallRecord:
        read_only = bool(self.host) and (self.binding or {}).get("effect") == "read_only"
        unknown = uncertain and self.started_at is not None and not read_only
        if unknown:
            message = f"Tool outcome is unknown. Verify before repeating. {message}"
        call = self.with_host(error_code=code, diagnostic=message[:1024] or code, wait_id=None)
        return replace(call, status="unknown_outcome" if unknown else "failed")


@dataclass(frozen=True, slots=True)
class ToolOutcomeRecord:
    batch_id: str
    tool_call_id: str
    attempt: int
    result: JsonObject
    is_error: bool = False
    control: JsonObject | None = None

    @property
    def key(self) -> tuple[str, str, int]:
        return self.batch_id, self.tool_call_id, self.attempt

    @property
    def resource_ids(self) -> tuple[str, ...]:
        refs = self.result.get("resource_refs")
        return tuple(r for r in refs if isinstance(r, str)) if isinstance(refs, list) else ()


@dataclass(frozen=True, slots=True)
class ToolBatchView:
    calls: tuple[ToolCallRecord, ...]
    outcomes: tuple[ToolOutcomeRecord, ...]

    @property
    def started_count(self) -> int:
        return sum(call.was_dispatched for call in self.calls)

    @property
    def latest(self) -> tuple[ToolCallRecord, ...]:
        return tuple({(c.batch_id, c.tool_call_id): c for c in self.calls}.values())

    def recovery_state(self, call: ToolCallRecord) -> str:
        if call.status.startswith("waiting_"):
            return "waiting"
        if call.status in {"failed", "aborted", "unknown_outcome"}:
            if call.status != "failed" or call.host:
                return call.status
        if any(o.key == call.key for o in self.outcomes):
            return "observed"
        return "unknown_outcome" if call.started_at is not None else "unstarted"

    def results(self) -> tuple[ToolOutcomeRecord, ...]:
        observations = {o.key: o for o in self.outcomes}
        return tuple(
            observations[c.key]
            if c.status == "completed" or c.status == "failed" and not c.host
            else diagnostic(c)
            for c in self.latest
        )


def diagnostic(call: ToolCallRecord) -> ToolOutcomeRecord:
    """Project a host decision for delivery only. Never persist it as an observation."""
    text = call.host.get("diagnostic") or (call.interaction or {}).get("error")
    if not text:
        text = (
            "Tool outcome is unknown."
            if call.status == "unknown_outcome"
            else "Tool call interrupted before start."
        )
    return ToolOutcomeRecord(
        *call.key,
        {
            "content": text,
            "error": text,
            "structured": {
                call.status: True,
                "error_code": call.host.get("error_code", call.status),
            },
        },
        True,
    )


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
    batch_behavior: ToolBatchBehavior = "serial"
    resumable: bool = False
    identity: str | None = None
    supports_unattended: bool = False
    source: str = "builtin"
    owner_id: str | None = None
    display_name: str | None = None
    permission_control: ToolPermissionControl = "host"
    ptc_by_default: bool = field(default=True, kw_only=True)

    def __post_init__(self) -> None:
        if self.batch_behavior not in {"serial", "parallel", "exclusive"}:
            raise ValueError("invalid tool batch behavior")
        if self.permission_control == "tool" and self.permission_mode == "approval":
            raise ValueError("tool-controlled permission must be auto or deny")

    @property
    def execution_effect(self) -> ToolEffect:
        """Effect trusted for authorization and recovery. Discovery may show a weaker hint."""
        return self.effect

    @property
    def binding(self) -> JsonObject:
        return {
            "identity": self.identity or self.name,
            "effect": self.execution_effect,
            "source": self.source,
            **({"resumable": True} if self.resumable else {}),
        }


def use_ptc(tool: ToolDefinition, enabled: bool, overrides: Mapping[str, bool]) -> bool:
    return enabled and overrides.get(tool.identity or tool.name, tool.ptc_by_default)


def same_json(left: Json, right: Json) -> bool:
    """Compare JSON values without Python's implicit bool-to-number conversion."""
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(same_json(v, right[k]) for k, v in left.items())
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            same_json(a, b) for a, b in zip(left, right, strict=True)
        )
    return isinstance(left, bool) == isinstance(right, bool) and left == right


def validate_call_facts(
    status: str, interaction: JsonObject | None, *, started: bool, observed: bool
) -> None:
    host = (interaction or {}).get("_host")
    if host is not None:
        if (
            not isinstance(host, dict)
            or not isinstance(host.get("submission_id"), str)
            or not host["submission_id"]
        ):
            raise ConflictError("invalid tool protocol")
        if status in {"waiting_user", "waiting_approval"} and (
            not isinstance(host.get("wait_id"), str) or not host["wait_id"]
        ):
            raise ConflictError("missing wait identity")
        if host.get("program_parent") is True:
            if status not in {"completed", "failed", "aborted"}:
                raise ConflictError("a program parent is only recorded at publication")
            if observed and status != "completed":
                raise ConflictError("a stopped program cannot publish an observation")
        elif status in {"completed", "waiting_user", "waiting_child"} and not started:
            raise ConflictError("tool requires a durable start")
        if (
            isinstance(diagnostic_text := host.get("diagnostic"), str)
            and len(diagnostic_text) > 1024
        ):
            raise ConflictError("tool diagnostic exceeds the host limit")
        if status == "failed" and not all(
            isinstance(host.get(k), str) and host[k] for k in ("error_code", "diagnostic")
        ):
            raise ConflictError("failed call requires a host diagnostic")
    if status in {"running", "unknown_outcome"} and not started:
        raise ConflictError("tool requires a durable start")
    if status == "completed" and not observed:
        raise ConflictError("terminal call requires its outcome")
    if (
        observed
        and status != "completed"
        and not (status in {"unknown_outcome", "aborted"} and started)
    ):
        raise ConflictError("tool status disagrees with its outcome")


def validate_call_transition(
    call: ToolCallRecord, previous: ToolCallRecord | None, observed: bool
) -> None:
    if call.status == "failed" and not call.host:
        raise ConflictError("failed call requires a host diagnostic")
    validate_call_facts(
        call.status,
        call.interaction,
        started=bool(call.started_at or (previous and previous.started_at)),
        observed=observed,
    )
    if previous:
        if previous.host and previous.host.get("submission_id") != call.host.get("submission_id"):
            raise ConflictError("tool admission changed")
        if (previous.seq, previous.tool_name) != (call.seq, call.tool_name):
            raise ConflictError("tool call identity changed")
        if not same_json(previous.arguments, call.arguments) and (
            previous.started_at is not None or previous.status not in {"ready", "waiting_approval"}
        ):
            raise ConflictError("tool arguments changed outside approval")
    started = previous.started_at if previous else None
    if started and (call.status == "ready" or call.started_at not in (None, started)):
        raise ConflictError("tool attempt already started")
    if call.status == "unknown_outcome" and not started:
        raise ConflictError("an unknown tool outcome requires a durable start")


def validate_attempt(attempt: int, previous_attempt: int | None) -> None:
    if attempt != 1 or previous_attempt is not None:
        raise ConflictError("a new tool operation requires a new call identity")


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
