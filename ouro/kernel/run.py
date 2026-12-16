from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Literal

from .errors import ConflictError
from .values import JsonObject, new_id, now

TOOL_EXECUTION_FAILED = "tool_execution_failed"

type RunBudgetReason = Literal["model_rounds", "input_tokens", "output_tokens", "elapsed_time"]


type RunPauseReason = (
    RunBudgetReason | Literal["context_blocked", "turn_policy_blocked", "usage_unavailable"]
)


type RunStatus = Literal["queued", "running", "suspended", "completed", "terminated"]
type SuspendReason = Literal["approval", "user_input", "child_wait"]
type TerminationReason = Literal["aborted", "failed", "paused"]

_NEXT = {
    "queued": {"running", "terminated"},
    "running": {"suspended", "completed", "terminated"},
    "suspended": {"running", "terminated"},
    "completed": set(),
    "terminated": set(),
}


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

    def resume_interrupted(self) -> RunRecord:
        """Resume a failed or paused decision with its original budget and round count."""
        if (
            self.kind != "agent"
            or self.status != "terminated"
            or self.termination_reason not in {"failed", "paused"}
        ):
            raise ConflictError(f"Cannot continue a {self.termination_reason or self.status} run")
        checkpoint = self.checkpoint.copy() if self.checkpoint else None
        if checkpoint:
            checkpoint.pop("error_code", None)
        if checkpoint and checkpoint.get("phase") == "request" and self.driver_id == "default":
            checkpoint = checkpoint | {"phase": "ready"}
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
