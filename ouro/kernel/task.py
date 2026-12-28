from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Literal

from .errors import ConflictError
from .schedule import TaskSchedule, next_occurrence
from .session import ApprovalMode
from .values import JsonObject, new_id, now

type TaskStatus = Literal["waiting", "running", "paused", "completed", "failed", "interrupted"]


@dataclass(frozen=True, slots=True)
class AgentTaskTarget:
    prompt: str
    workspace: str
    model: str
    approval_mode: ApprovalMode = "review"
    unattended: bool = True
    session_mode: Literal["new", "reuse"] = "new"
    reasoning: JsonObject = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.approval_mode not in {"ask", "review", "full_auto"}:
            raise ValueError(f"invalid task approval_mode: {self.approval_mode!r}")
        if type(self.unattended) is not bool:
            raise ValueError("task unattended must be a boolean")
        if self.session_mode not in {"new", "reuse"}:
            raise ValueError(f"invalid task session_mode: {self.session_mode!r}")

    @property
    def has_absolute_workspace(self) -> bool:
        """Test stored evidence without expanding a relative path or a user's home."""
        return (
            isinstance(self.workspace, str)
            and "\0" not in self.workspace
            and Path(self.workspace).is_absolute()
        )

    def matches_workspace(self, workspace: str | None) -> bool:
        return isinstance(workspace, str) and Path(workspace) == Path(self.workspace)


@dataclass(frozen=True, slots=True)
class TaskRecord:
    title: str
    schedule: TaskSchedule
    target: AgentTaskTarget
    task_id: str = field(default_factory=new_id)
    revision: int = 0
    enabled: bool = True
    next_run_at: datetime | None = None
    status: TaskStatus = "waiting"
    active_execution_id: str | None = None
    last_execution_id: str | None = None
    created_at: datetime = field(default_factory=now)
    updated_at: datetime = field(default_factory=now)
    session_id: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class TaskExecution:
    task_id: str
    scheduled_at: datetime
    session_id: str
    run_id: str
    execution_id: str = field(default_factory=new_id)
    status: TaskStatus = "waiting"
    result: JsonObject | None = None
    task_revision: int = 0
    claimed_at: datetime = field(default_factory=now)
    cancel_requested: bool = False
    awaiting_approval: bool = False
    error: str | None = None
    target: AgentTaskTarget | None = None
    ended_at: datetime | None = None


def claim_occurrence(task: TaskRecord, execution: TaskExecution) -> TaskRecord:
    """Reserve the due occurrence and skip missed occurrences up to the claim time."""
    if (
        not task.enabled
        or task.active_execution_id is not None
        or execution.task_id != task.task_id
        or execution.task_revision != task.revision
        or execution.scheduled_at != task.next_run_at
        or execution.claimed_at < execution.scheduled_at
        or execution.status not in {"waiting", "running"}
        or execution.ended_at is not None
        or execution.target not in (None, task.target)
        or task.schedule.ends_at is not None
        and execution.claimed_at > task.schedule.ends_at
    ):
        raise ConflictError("task occurrence is not available to claim")
    return replace(
        task,
        next_run_at=next_occurrence(task.schedule, execution.claimed_at),
        active_execution_id=execution.execution_id,
        last_execution_id=execution.execution_id,
        status=execution.status,
        revision=task.revision + 1,
    )


def advance_execution(
    task: TaskRecord, previous: TaskExecution, proposed: TaskExecution, at: datetime
) -> tuple[TaskRecord, TaskExecution]:
    terminal = proposed.status in {"failed", "completed", "interrupted"}
    accepted = replace(
        proposed,
        target=proposed.target or previous.target,
        cancel_requested=proposed.cancel_requested or previous.cancel_requested,
        ended_at=(proposed.ended_at or previous.ended_at or at) if terminal else None,
    )
    if accepted == previous:
        return task, previous
    if (
        task.active_execution_id != accepted.execution_id
        or previous.status in {"failed", "completed", "interrupted"}
        or replace(
            previous,
            status=accepted.status,
            result=accepted.result,
            cancel_requested=accepted.cancel_requested,
            awaiting_approval=accepted.awaiting_approval,
            error=accepted.error,
            ended_at=accepted.ended_at,
        )
        != accepted
    ):
        raise ConflictError("execution identity or terminal result changed")
    status = accepted.status
    if terminal and not task.enabled:
        status = "paused"
    elif terminal and task.next_run_at is not None:
        status = "waiting"
    return replace(
        task,
        status=status,
        active_execution_id=None if terminal else accepted.execution_id,
        revision=task.revision + 1,
    ), accepted
