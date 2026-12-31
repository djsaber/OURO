import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from math import isfinite
from typing import Any, Literal

from .errors import ConflictError
from .host_tools import APPROVAL_EXEMPT_IDENTITIES, host_tool_identity
from .run import SuspendReason
from .values import Json, JsonObject, new_id, now

ToolSource = Literal["builtin", "builtin_plugin", "user_plugin", "mcp"]
ToolExecutionMode = Literal["sequential", "parallel"]

ToolBatchBehavior = Literal["serial", "parallel", "exclusive"]

ExternalToolEffect = Literal["read_only", "state_changing", "unknown"]
ToolEffect = Literal["control", "read_only", "state_changing", "unknown"]


@dataclass(frozen=True, slots=True)
class FileScope:
    """Pure, optional local-file scope covering a call's entire external effect."""

    additive: bool
    paths: tuple[str, ...] = ()
    # Populated only by the host, never trusted from a tool declaration.
    base_dir: str = ""
    resolved_paths: tuple[str, ...] | None = None


def valid_file_scope(
    additive: object,
    paths: object,
    *,
    allow_list: bool = False,
) -> FileScope | None:
    """Validate a declared FileScope from a trusted local tool or host record."""
    allowed_paths = (tuple, list) if allow_list else tuple
    if (
        type(additive) is not bool
        or not isinstance(paths, allowed_paths)
        or not all(isinstance(path, str) and path for path in paths)
    ):
        return None
    return FileScope(additive=additive, paths=tuple(paths))


def encode_file_scope(scope: FileScope | None) -> JsonObject | None:
    if scope is None:
        return None
    return {
        "additive": scope.additive,
        "paths": list(scope.paths),
        "base_dir": scope.base_dir,
        "resolved_paths": list(scope.resolved_paths) if scope.resolved_paths is not None else None,
    }


def decode_file_scope(raw: object) -> tuple[bool, FileScope | None]:
    """Decode an optional persisted FileScope, returning (valid, scope)."""
    if raw is None:
        return True, None
    if not isinstance(raw, dict):
        return False, None
    scope = valid_file_scope(raw.get("additive"), raw.get("paths"), allow_list=True)
    base = raw.get("base_dir")
    targets = raw.get("resolved_paths")
    if scope is None or not isinstance(base, str) or "resolved_paths" not in raw:
        return False, None
    if targets is None:
        # The user can correct an unresolved path by explicitly editing the arguments.
        return True, replace(scope, base_dir=base)
    if (
        not base
        or not isinstance(targets, list)
        or len(targets) != len(scope.paths)
        or not all(isinstance(path, str) and path for path in targets)
    ):
        return False, None
    return True, replace(scope, base_dir=base, resolved_paths=tuple(targets))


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
class ToolAuthority:
    binding: JsonObject | None = None
    granted: Literal["none", "user", "reviewer"] = "none"
    approval: JsonObject | None = None
    pending_answer: JsonObject | None = None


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

    host: JsonObject = field(default_factory=dict)
    authority: ToolAuthority = field(default_factory=ToolAuthority)
    mode_activations: tuple[str, ...] = field(default=(), compare=False, repr=False)

    def public(self) -> dict[str, Any]:
        return dict(
            batch_id=self.batch_id,
            tool_call_id=self.tool_call_id,
            seq=self.seq,
            tool_name=self.tool_name,
            arguments=self.arguments,
            status=self.status,
            attempt=self.attempt,
            interaction=self.interaction,
            started_at=self.started_at,
            wait_id=self.wait_id,
        )

    @property
    def wait_id(self) -> str | None:
        value = self.host.get("wait_id")
        return value if isinstance(value, str) else None

    @property
    def key(self) -> tuple[str, str, int]:
        return self.batch_id, self.tool_call_id, self.attempt

    def with_host(self, **facts: Json) -> ToolCallRecord:
        host: JsonObject = {"submission_id": self.batch_id}
        return replace(self, host=host | self.host | facts)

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
        return replace(call, status=status, interaction=data or None)

    def unavailable(self, hint: str | None = None) -> ToolCallRecord:
        return self.failure("unavailable", hint or f"unknown tool: {self.tool_name}")

    def failure(self, code: str, message: str, *, uncertain: bool = False) -> ToolCallRecord:
        read_only = bool(self.host) and (self.authority.binding or {}).get("effect") == "read_only"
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
    # Transferred to the durable host call alongside the public result.
    session_observation: JsonObject | None = None
    notice: str | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if self.notice is not None and (not isinstance(self.notice, str) or len(self.notice) > 512):
            object.__setattr__(self, "notice", None)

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
    text = call.host.get("diagnostic")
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
    batch_behavior: ToolBatchBehavior = "serial"
    resumable: bool = False
    identity: str | None = None
    supports_unattended: bool = False
    source: ToolSource = "builtin"
    owner_id: str | None = None
    display_name: str | None = None
    ptc_by_default: bool = field(default=True, kw_only=True)
    controls_agents: bool = field(default=False, kw_only=True)
    metadata: JsonObject = field(default_factory=dict, kw_only=True)
    execution_variant: str | None = field(default=None, kw_only=True)
    execution_effect: ToolEffect = field(init=False)

    def __post_init__(self) -> None:
        if self.source not in {"builtin", "builtin_plugin", "user_plugin", "mcp"}:
            raise ValueError("invalid tool source")
        if self.effect not in {"control", "read_only", "state_changing", "unknown"}:
            raise ValueError("invalid tool effect")
        if self.source == "mcp" and self.effect == "control":
            raise ValueError("MCP tools cannot declare the control effect")
        if self.batch_behavior not in {"serial", "parallel", "exclusive"}:
            raise ValueError("invalid tool batch behavior")
        # Remote discovery hints do not confer read-only authorization.
        untrusted_read = (
            self.source == "mcp"
            and self.effect == "read_only"
            and self.metadata.get("effect_source") == "mcp_annotation"
            and self.metadata.get("trust_annotations") is not True
        )
        object.__setattr__(self, "execution_effect", "unknown" if untrusted_read else self.effect)

    @property
    def approval_exempt(self) -> bool:
        return (
            self.source == "builtin"
            and self.identity in APPROVAL_EXEMPT_IDENTITIES
            and self.identity == host_tool_identity(self.name)
        )

    @property
    def binding(self) -> JsonObject:
        return {
            "identity": self.identity or self.name,
            "effect": self.execution_effect,
            "source": self.source,
            **(
                {"execution_variant": self.execution_variant}
                if self.execution_variant is not None
                else {}
            ),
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


def clone_json_value(value: object) -> Json:
    """Return an isolated host-owned copy of a strictly valid JSON value."""
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        if not isfinite(value):
            raise ValueError("JSON numbers must be finite")
        return value
    if isinstance(value, list):
        return [clone_json_value(item) for item in value]
    if isinstance(value, dict):
        cloned: JsonObject = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("JSON object keys must be strings")
            cloned[key] = clone_json_value(item)
        return cloned
    raise ValueError(f"unsupported JSON value type: {type(value).__name__}")


def clone_json_object(value: object) -> JsonObject:
    """Return an isolated host-owned copy of a strictly valid JSON object."""
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    cloned = clone_json_value(value)
    assert isinstance(cloned, dict)
    return cloned


def validate_call_facts(status: str, host: JsonObject, *, started: bool, observed: bool) -> None:
    if host:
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
        call.host,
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
