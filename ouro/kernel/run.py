from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from functools import cache
from typing import Literal, cast, get_args, get_type_hints

from .errors import ConflictError
from .values import Json, JsonObject, new_id, now

TOOL_EXECUTION_FAILED = "tool_execution_failed"

type RunBudgetReason = Literal["model_rounds", "input_tokens", "output_tokens", "elapsed_time"]


type RunPauseReason = (
    RunBudgetReason | Literal["context_blocked", "turn_policy_blocked", "usage_unavailable"]
)


type RunStatus = Literal["queued", "running", "suspended", "completed", "terminated"]
type SuspendReason = Literal["approval", "user_input", "child_wait"]
type TerminationReason = Literal["aborted", "failed", "paused"]
type PublicRunStatus = Literal[
    "queued",
    "running",
    "waiting_approval",
    "waiting_user",
    "waiting_child",
    "completed",
    "aborted",
    "failed",
    "paused",
]

_SUSPEND_PUBLIC_STATUS: dict[SuspendReason, PublicRunStatus] = {
    "approval": "waiting_approval",
    "user_input": "waiting_user",
    "child_wait": "waiting_child",
}


def public_run_status(
    status: RunStatus,
    suspend_reason: SuspendReason | None = None,
    termination_reason: TerminationReason | None = None,
) -> PublicRunStatus:
    if termination_reason is not None:
        return termination_reason
    if suspend_reason is not None:
        return _SUSPEND_PUBLIC_STATUS[suspend_reason]
    if status == "suspended":
        raise ValueError("suspended run requires a wait reason")
    if status == "terminated":
        raise ValueError("terminated run requires a termination reason")
    return status


_NEXT = {
    "queued": {"running", "terminated"},
    "running": {"suspended", "completed", "terminated"},
    "suspended": {"running", "terminated"},
    "completed": set(),
    "terminated": set(),
}


@cache
def _checkpoint_types() -> dict[str, object]:
    return get_type_hints(RunCheckpoint)


type RunPhase = Literal[
    "ready",
    "request",
    "assistant",
    "model_tools",
    "tools",
    "after_tools",
    "continue",
]


@dataclass(frozen=True, slots=True)
class RunCheckpoint:
    """Transitions over the durable run facts, including driver-owned JSON."""

    phase: RunPhase | None = None
    rounds: int = 0
    driver: Json = None
    model_route: str | None = None
    provider_id: str | None = None
    endpoint_id: str | None = None
    model_id: str | None = None
    message_id: str | None = None
    request_id: str | None = None
    error_code: str | None = None
    delivery_id: str | None = None
    settling_batch_id: str | None = None
    media_elided_through_seq: int | None = None
    tool_count: int = 0
    automatic: bool = False
    usage_available: bool = False
    initiator_id: str | None = None
    parent_run_id: str | None = None
    mode_activations: Json = None
    producer: str | None = None
    submission: JsonObject | None = None
    program: JsonObject | None = None
    next_index: int = 0
    skipped: str | None = None

    def validate(self) -> None:
        """Check untrusted checkpoint data before admitting it into durable history."""
        if self.phase is not None and self.phase not in get_args(RunPhase.__value__):
            raise ValueError("invalid run phase")
        types = _checkpoint_types()
        for spec in fields(self):
            value = getattr(self, spec.name)
            if value is None and spec.default is None:
                continue
            if types[spec.name] is int or types[spec.name] == int | None:
                valid = type(value) is int and value >= 0
            elif types[spec.name] is bool:
                valid = type(value) is bool
            elif types[spec.name] == str | None:
                valid = isinstance(value, str)
            elif types[spec.name] == JsonObject | None:
                valid = isinstance(value, dict)
            else:
                continue
            if not valid:
                raise ValueError(f"invalid checkpoint field {spec.name}")
        ids = self.mode_activations
        if ids is not None and (
            not isinstance(ids, list) or not all(isinstance(v, str) for v in ids)
        ):
            raise ValueError("invalid mode activations")

    @property
    def has_active_tools(self) -> bool:
        return self.phase in {"tools", "model_tools"}

    def clear_submission(self) -> RunCheckpoint:
        return replace(
            self,
            submission=None,
            program=None,
            next_index=0,
            settling_batch_id=None,
            skipped=None,
            producer=None,
        )

    def next_decision(self) -> RunCheckpoint:
        return replace(self.clear_submission(), driver=None, error_code=None)

    def with_phase(self, phase: RunPhase) -> RunCheckpoint:
        return replace(self, phase=phase)

    def with_error_code(self, code: str) -> RunCheckpoint:
        return replace(self, error_code=code)

    def with_delivery(self, delivery_id: str) -> RunCheckpoint:
        return replace(self, delivery_id=delivery_id)

    def mark_settling(self, batch_id: str) -> RunCheckpoint:
        return replace(self, settling_batch_id=batch_id)

    def add_tool_starts(self, starts: int) -> RunCheckpoint:
        return replace(self, tool_count=self.tool_count + starts)

    def with_model_identity(self, identity: Mapping[str, Json]) -> RunCheckpoint:
        return replace(
            self,
            provider_id=cast(str | None, identity.get("provider_id", self.provider_id)),
            endpoint_id=cast(str | None, identity.get("endpoint_id", self.endpoint_id)),
            model_id=cast(str | None, identity.get("model_id", self.model_id)),
        )

    def with_submission(self, values: Mapping[str, Json]) -> RunCheckpoint:
        return replace(
            self,
            producer=cast(str | None, values.get("producer")),
            submission=cast(JsonObject | None, values.get("submission")),
            program=cast(JsonObject | None, values.get("program")),
            next_index=0,
        )

    def begin_request(
        self,
        selected: Mapping[str, Json],
        *,
        rounds: int,
        request_id: str,
        mode_activations: Json,
        media_elided_through_seq: int | None,
    ) -> RunCheckpoint:
        return replace(
            self.next_decision().with_model_identity(selected),
            phase="request",
            rounds=rounds,
            request_id=request_id,
            mode_activations=mode_activations,
            media_elided_through_seq=media_elided_through_seq,
        )

    def accept_response(
        self,
        *,
        has_calls: bool,
        rounds: int,
        message_id: str,
        usage_available: bool,
        submission: Mapping[str, Json],
    ) -> RunCheckpoint:
        return replace(
            self.with_submission(submission),
            phase="model_tools" if has_calls else "assistant",
            usage_available=usage_available,
            rounds=rounds,
            message_id=message_id,
        )

    def begin_tools(self, driver: Json) -> RunCheckpoint:
        return replace(self, phase="tools", driver=driver)

    def resume_interrupted(self, driver_id: str) -> RunCheckpoint:
        phase = "ready" if self.phase == "request" and driver_id == "default" else self.phase
        return replace(self, phase=phase, error_code=None)


def require_run_transition(current: RunStatus, target: RunStatus) -> None:
    if target not in _NEXT[current]:
        raise ConflictError(f"cannot transition {current} run to {target}")


@dataclass(frozen=True, slots=True)
class RunBudget:
    max_model_rounds: int | None = None
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    max_elapsed_seconds: float | None = None

    def __post_init__(self) -> None:
        for limit in (self.max_model_rounds, self.max_input_tokens, self.max_output_tokens):
            if limit is not None and (type(limit) is not int or limit <= 0):
                raise ValueError("budget limits must be positive integers")
        seconds = self.max_elapsed_seconds
        if seconds is not None and (
            type(seconds) not in (int, float) or not 0 < seconds < float("inf")
        ):
            raise ValueError("budget limits must be positive and finite")

    def remaining(self, *, rounds: int, inputs: int, outputs: int, elapsed: float) -> RunBudget:
        reason = self.exceeded_reason(
            next_model_round=rounds + 1,
            input_tokens=inputs,
            output_tokens=outputs,
            elapsed_seconds=elapsed,
        )
        if reason:
            raise ConflictError(f"root budget exhausted: {reason}")
        return RunBudget(
            None if self.max_model_rounds is None else self.max_model_rounds - rounds,
            None if self.max_input_tokens is None else self.max_input_tokens - inputs,
            None if self.max_output_tokens is None else self.max_output_tokens - outputs,
            None if self.max_elapsed_seconds is None else self.max_elapsed_seconds - elapsed,
        )

    def constrained_by(self, upper_bound: RunBudget) -> RunBudget:
        """Return the pointwise tighter policy without mutating either operand."""

        def tighter[T: int | float](
            requested: T | None,
            limit: T | None,
        ) -> T | None:
            if requested is None:
                return limit
            if limit is None:
                return requested
            return min(requested, limit)

        return RunBudget(
            max_model_rounds=tighter(
                self.max_model_rounds,
                upper_bound.max_model_rounds,
            ),
            max_input_tokens=tighter(
                self.max_input_tokens,
                upper_bound.max_input_tokens,
            ),
            max_output_tokens=tighter(
                self.max_output_tokens,
                upper_bound.max_output_tokens,
            ),
            max_elapsed_seconds=tighter(
                self.max_elapsed_seconds,
                upper_bound.max_elapsed_seconds,
            ),
        )

    def exceeded_reason(
        self,
        *,
        next_model_round: int,
        input_tokens: int,
        output_tokens: int,
        elapsed_seconds: float,
    ) -> RunBudgetReason | None:
        if self.max_model_rounds is not None and next_model_round > self.max_model_rounds:
            return "model_rounds"
        if self.max_input_tokens is not None and input_tokens >= self.max_input_tokens:
            return "input_tokens"
        if self.max_output_tokens is not None and output_tokens >= self.max_output_tokens:
            return "output_tokens"
        if self.max_elapsed_seconds is not None and elapsed_seconds >= self.max_elapsed_seconds:
            return "elapsed_time"
        return None


@dataclass(frozen=True, slots=True)
class RunRecord:
    session_id: str
    history_epoch: int
    run_id: str = field(default_factory=lambda: new_id("run"))
    kind: Literal["agent", "compaction"] = "agent"
    origin: Literal["user", "host", "follow_up", "plugin", "delegation", "task"] = "user"
    driver_id: str = "default"
    status: RunStatus = "queued"
    suspend_reason: SuspendReason | None = None
    termination_reason: TerminationReason | None = None
    abort_requested: bool = False
    budget: RunBudget | None = None
    checkpoint: RunCheckpoint = field(default_factory=RunCheckpoint)
    error: str | None = None
    created_at: datetime = field(default_factory=now)
    updated_at: datetime = field(default_factory=now)

    def __post_init__(self) -> None:
        if self.status not in _NEXT or self.history_epoch < 0:
            raise ValueError("invalid run status or epoch")
        if (self.status == "suspended") != (self.suspend_reason is not None):
            raise ValueError("suspended run requires a wait reason")
        if (self.status == "terminated") != (self.termination_reason is not None):
            raise ValueError("terminated run requires a termination reason")

    def with_checkpoint(self, checkpoint: RunCheckpoint) -> RunRecord:
        return replace(self, checkpoint=checkpoint)

    def resume_interrupted(self) -> RunRecord:
        """Resume a failed or paused decision with its original budget and round count."""
        if (
            self.kind != "agent"
            or self.status != "terminated"
            or self.termination_reason not in {"failed", "paused"}
        ):
            raise ConflictError(f"Cannot continue a {self.termination_reason or self.status} run")
        checkpoint = self.checkpoint.resume_interrupted(self.driver_id)
        return replace(
            self,
            status="running",
            termination_reason=None,
            error=None,
            checkpoint=checkpoint,
            updated_at=now(),
        )

    def require_transition(self, status: RunStatus) -> None:
        require_run_transition(self.status, status)

    @property
    def public_status(self) -> PublicRunStatus:
        return public_run_status(self.status, self.suspend_reason, self.termination_reason)

    def transition(
        self,
        status: RunStatus,
        *,
        suspend_reason: SuspendReason | None = None,
        termination_reason: TerminationReason | None = None,
    ) -> RunRecord:
        self.require_transition(status)
        return replace(
            self,
            status=status,
            suspend_reason=suspend_reason,
            termination_reason=termination_reason,
            updated_at=now(),
        )
