from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Literal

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

    facts: Mapping[str, Json]

    def to_dict(self) -> JsonObject:
        return dict(self.facts)

    def _text(self, key: str) -> str | None:
        value = self.facts.get(key)
        return value if isinstance(value, str) else None

    @property
    def phase(self) -> str | None:
        return self._text("phase")

    @property
    def has_active_tools(self) -> bool:
        return self.phase in {"tools", "model_tools"}

    @property
    def rounds(self) -> int:
        value = self.facts.get("rounds")
        return value if type(value) is int else 0

    @property
    def driver(self) -> Json:
        return self.facts.get("driver")

    @property
    def model_route(self) -> str | None:
        return self._text("model_route")

    @property
    def endpoint_id(self) -> str | None:
        return self._text("endpoint_id")

    @property
    def model_id(self) -> str | None:
        return self._text("model_id")

    @property
    def message_id(self) -> str | None:
        return self._text("message_id")

    @property
    def error_code(self) -> str | None:
        return self._text("error_code")

    @property
    def delivery_id(self) -> str | None:
        return self._text("delivery_id")

    @property
    def settling_batch_id(self) -> str | None:
        return self._text("settling_batch_id")

    @property
    def media_elided_through_seq(self) -> int | None:
        seq = self.facts.get("media_elided_through_seq")
        return seq if type(seq) is int else None

    def clear_submission(self) -> RunCheckpoint:
        """Discard a consumed or abandoned submission, retaining run-wide counters."""
        transient = {"submission", "program", "next_index", "settling_batch_id", "skipped"}
        return RunCheckpoint({k: v for k, v in self.facts.items() if k not in transient})

    def next_decision(self) -> RunCheckpoint:
        facts = self.clear_submission().to_dict()
        for key in ("producer", "driver", "error_code"):
            facts.pop(key, None)
        return RunCheckpoint(facts)

    def with_phase(self, phase: RunPhase) -> RunCheckpoint:
        return RunCheckpoint({**self.facts, "phase": phase})

    def with_error_code(self, code: str) -> RunCheckpoint:
        return RunCheckpoint({**self.facts, "error_code": code})

    def with_delivery(self, delivery_id: str) -> RunCheckpoint:
        return RunCheckpoint({**self.facts, "delivery_id": delivery_id})

    def mark_settling(self, batch_id: str) -> RunCheckpoint:
        return RunCheckpoint({**self.facts, "settling_batch_id": batch_id})

    def add_tool_starts(self, starts: int) -> RunCheckpoint:
        if not starts:
            return self
        count = self.facts.get("tool_count")
        return RunCheckpoint(
            {**self.facts, "tool_count": (count if type(count) is int else 0) + starts}
        )

    def with_model_identity(self, identity: Mapping[str, Json]) -> RunCheckpoint:
        facts = self.to_dict()
        for key in ("provider_id", "endpoint_id", "model_id"):
            if key in identity:
                facts[key] = identity[key]
        return RunCheckpoint(facts)

    def begin_request(
        self,
        selected: Mapping[str, Json],
        *,
        rounds: int,
        request_id: str,
        mode_activations: Json,
        media_elided_through_seq: int | None,
    ) -> RunCheckpoint:
        return RunCheckpoint(
            {
                **self.next_decision().with_model_identity(selected).facts,
                "phase": "request",
                "rounds": rounds,
                "request_id": request_id,
                "mode_activations": mode_activations,
                "media_elided_through_seq": media_elided_through_seq,
            }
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
        return RunCheckpoint(
            {
                **self.facts,
                **submission,
                "phase": "model_tools" if has_calls else "assistant",
                "usage_available": usage_available,
                "rounds": rounds,
                "message_id": message_id,
            }
        )

    def begin_tools(self, driver: Json) -> RunCheckpoint:
        return RunCheckpoint({**self.facts, "phase": "tools", "driver": driver})

    def resume_interrupted(self, driver_id: str) -> RunCheckpoint:
        resumed = self.to_dict()
        resumed.pop("error_code", None)
        if self.phase == "request" and driver_id == "default":
            resumed["phase"] = "ready"
        return RunCheckpoint(resumed)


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
        if any(
            v is not None and v <= 0
            for v in (
                self.max_model_rounds,
                self.max_input_tokens,
                self.max_output_tokens,
                self.max_elapsed_seconds,
            )
        ):
            raise ValueError("budget limits must be positive")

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
    checkpoint: JsonObject | None = None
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

    @property
    def checkpoint_state(self) -> RunCheckpoint:
        return RunCheckpoint(self.checkpoint or {})

    def with_checkpoint(self, checkpoint: RunCheckpoint | None) -> RunRecord:
        raw = checkpoint.to_dict() if checkpoint is not None else None
        return replace(self, checkpoint=raw if raw else None)

    def resume_interrupted(self) -> RunRecord:
        """Resume a failed or paused decision with its original budget and round count."""
        if (
            self.kind != "agent"
            or self.status != "terminated"
            or self.termination_reason not in {"failed", "paused"}
        ):
            raise ConflictError(f"Cannot continue a {self.termination_reason or self.status} run")
        checkpoint = (
            self.checkpoint_state.resume_interrupted(self.driver_id).to_dict()
            if self.checkpoint is not None
            else None
        )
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
