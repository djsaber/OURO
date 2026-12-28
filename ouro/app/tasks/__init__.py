"""Claim scheduled occurrences and drive them through durable session inputs."""

import asyncio
import logging
from contextlib import suppress
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path

from ouro.app.execution.engine import RunEngine
from ouro.app.sessions.inputs import input_message
from ouro.kernel.errors import ConflictError, MissingRecordError
from ouro.kernel.ports.storage import (
    SessionLedgerPort,
    SessionQueryPort,
    TaskStorePort,
    message_text,
)
from ouro.kernel.run import RunRecord
from ouro.kernel.schedule import TaskSchedule, next_occurrence
from ouro.kernel.session import QueuedInput, SessionMeta, SessionUiMeta
from ouro.kernel.task import AgentTaskTarget, TaskExecution, TaskRecord, TaskStatus
from ouro.kernel.values import new_id, now

_WORKSPACE_ERROR = "Cannot verify the task workspace. Edit the task and specify its directory."


def _normalize_target(target: AgentTaskTarget) -> AgentTaskTarget:
    workspace = target.workspace
    if not isinstance(workspace, str) or not workspace.strip() or "\0" in workspace:
        raise ValueError("A task requires a valid workspace directory")
    try:
        directory = Path(workspace).expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("Cannot resolve the task workspace") from exc
    return replace(target, workspace=str(directory))


class Tasks:
    def __init__(
        self,
        store: TaskStorePort,
        ledger: SessionLedgerPort,
        query: SessionQueryPort,
        runs: RunEngine,
    ) -> None:
        self.store = store
        self.ledger = ledger
        self.query = query
        self.runs = runs
        self.changed = asyncio.Event()
        self.timer: asyncio.Task[None] | None = None

    async def recover(self) -> None:
        """Check outstanding claims before a child result or the queue can resume them."""
        for task in self.store.list_tasks():
            if not task.active_execution_id:
                continue
            execution = self.store.list_executions(task.task_id, limit=1)[0]
            if execution.cancel_requested:
                await self.cancel(task.task_id)
                continue
            target = execution.target or task.target
            try:
                session = self.query.get_session(execution.session_id)
            except MissingRecordError:
                session = None  # The claim can precede session creation.
            if not target.has_absolute_workspace or (
                session is not None and not target.matches_workspace(session.meta.workspace)
            ):
                self._stop_unbound(execution)

    def start(self) -> None:
        self.dispatch_due()
        self.timer = asyncio.create_task(self._clock())

    def _stop_unbound(self, execution: TaskExecution) -> None:
        sid = execution.session_id
        try:
            run = self.query.get_run(sid, execution.run_id)
        except MissingRecordError:
            self.ledger.cancel_queued_input(sid, execution.run_id)
            self.store.record_execution(replace(execution, status="failed", error=_WORKSPACE_ERROR))
            return
        if run.status not in {"completed", "terminated"}:
            run = replace(
                run.transition("terminated", termination_reason="aborted"), error=_WORKSPACE_ERROR
            )
            self.ledger.finish_run(sid, run)
        self._settle(execution, run)

    async def close(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
            with suppress(asyncio.CancelledError):
                await self.timer
            self.timer = None

    async def _clock(self) -> None:
        while True:
            self.changed.clear()
            instant = now()
            self.dispatch_due(instant)
            future = [
                t.next_run_at
                for t in self.store.list_tasks()
                if t.enabled
                and not t.active_execution_id
                and t.next_run_at
                and t.next_run_at > instant
            ]
            delay = max(0, (min(future) - now()).total_seconds()) if future else None
            try:
                async with asyncio.timeout(delay):
                    await self.changed.wait()
            except TimeoutError:
                continue

    def save(self, task: TaskRecord, *, at: datetime | None = None) -> TaskRecord:
        target = _normalize_target(task.target)
        if not task.target.has_absolute_workspace and (
            self.store.get_task(task.task_id).target.workspace == task.target.workspace
        ):
            # An unrelated edit must not bind an old relative path to today's directory.
            raise ValueError(_WORKSPACE_ERROR)
        next_run = (
            next_occurrence(task.schedule, at or now(), inclusive=True) if task.enabled else None
        )
        status: TaskStatus = (
            task.status
            if task.active_execution_id
            else "paused"
            if not task.enabled
            else "waiting"
            if next_run
            else "completed"
        )
        updated = self.store.save_task(
            replace(task, target=target, next_run_at=next_run, status=status)
        )
        self.changed.set()
        return updated

    def delete(self, task_id: str, *, expected_revision: int | None = None) -> None:
        self.store.delete_task(task_id, expected_revision=expected_revision)
        self.changed.set()

    def create(
        self,
        title: str,
        schedule: TaskSchedule,
        target: AgentTaskTarget,
        *,
        at: datetime | None = None,
    ) -> TaskRecord:
        task = self.store.create_task(
            TaskRecord(
                title,
                schedule,
                _normalize_target(target),
                next_run_at=next_occurrence(schedule, at or now(), inclusive=True),
            )
        )

        self.changed.set()
        return task

    def dispatch_due(self, at: datetime | None = None) -> int:
        """Recover an existing claim or reserve one eligible occurrence per task."""
        instant = at or now()
        claimed = 0
        for task in self.store.list_tasks():
            if task.active_execution_id:
                execution = self.store.list_executions(task.task_id, limit=1)[0]
            elif not task.enabled or task.next_run_at is None:
                continue
            elif not task.target.has_absolute_workspace:
                self.store.save_task(
                    replace(task, enabled=False, next_run_at=None, status="paused")
                )
                logging.getLogger(__name__).warning(
                    "Task %s paused. %s", task.task_id, _WORKSPACE_ERROR
                )
                continue
            elif task.schedule.ends_at and instant > task.schedule.ends_at:
                self.store.save_task(replace(task, next_run_at=None, status="completed"))
                continue
            elif task.next_run_at <= instant:
                previous = (
                    self.store.list_executions(task.task_id, limit=1)
                    if task.target.session_mode == "reuse"
                    else []
                )
                reusable_session_id: str | None = None
                if previous:
                    try:
                        prior_session = self.query.get_session(previous[0].session_id)
                    except MissingRecordError:
                        prior_session = None
                    if prior_session is not None and task.target.matches_workspace(
                        prior_session.meta.workspace
                    ):
                        if prior_session.state.active_run_id:
                            continue
                        reusable_session_id = previous[0].session_id
                execution = TaskExecution(
                    task.task_id,
                    task.next_run_at,
                    reusable_session_id or new_id("ses"),
                    new_id("run"),
                    task_revision=task.revision,
                    claimed_at=instant,
                    target=task.target,
                )
                try:
                    self.store.record_execution(execution)
                except ConflictError:
                    continue
                claimed += 1
            else:
                continue
            self._dispatch(task, execution)
        return claimed

    def _dispatch(self, task: TaskRecord, execution: TaskExecution) -> None:
        target = execution.target or task.target
        sid = execution.session_id
        try:
            run = self.query.get_run(sid, execution.run_id)
        except MissingRecordError:
            pass
        else:
            self._settle(execution, run)
            return
        entry = QueuedInput(
            {"text": target.prompt, "execution_id": execution.execution_id},
            input_id=execution.run_id,
            source="task",
            created_at=execution.claimed_at,
        )
        try:
            self.query.get_session(sid)
        except MissingRecordError:
            self.ledger.create_session(
                SessionMeta(
                    sid,
                    namespace="task",
                    workspace=target.workspace,
                    model_route=target.model,
                    reasoning=target.reasoning,
                    approval_mode=target.approval_mode,
                    unattended=target.unattended,
                ),
                SessionUiMeta(task.title),
                entry,
            )
        else:
            self.ledger.enqueue_input(sid, entry)
        session = self.query.get_session(sid)
        pending = self.query.list_queued_inputs(sid)
        if not session.state.active_run_id and pending and pending[0].input_id == entry.input_id:
            self.ledger.start_run(
                sid,
                RunRecord(
                    sid,
                    session.state.history_epoch,
                    run_id=execution.run_id,
                    origin="task",
                    budget=self.runs.default_budget(session),
                ),
                consumed_input_ids=(entry.input_id,),
                messages=(input_message(entry),),
                queued=True,
            )
        self.runs.scheduler.wake(sid)

    def settle(self, run: RunRecord) -> None:
        self.changed.set()
        if run.origin != "task":
            return
        if execution := self.store.active_execution(run.run_id):
            self._settle(execution, run)

    def _settle(self, execution: TaskExecution, run: RunRecord) -> None:
        status: TaskStatus = "waiting" if run.status == "queued" else "running"
        if run.status == "suspended" and run.suspend_reason in {"approval", "user_input"}:
            status = "paused"
        elif run.status == "completed":
            status = "completed"
        elif run.status == "terminated":
            status = "interrupted" if run.termination_reason == "aborted" else "failed"
        result = None
        if run.status in {"completed", "terminated"}:
            outcome = self.query.run_result(run.session_id, run.run_id)
            result = asdict(outcome) | {
                "text": message_text(self.query, run.session_id, outcome.message_id)
            }
        self.store.record_execution(
            replace(
                execution,
                status=status,
                result=result,
                awaiting_approval=run.suspend_reason == "approval",
                error=run.error,
            )
        )

    async def cancel(self, task_id: str, *, expected_execution: str | None = None) -> None:
        task = self.store.get_task(task_id)
        if expected_execution is not None and task.active_execution_id != expected_execution:
            raise ConflictError("task execution changed")
        if not task.active_execution_id:
            return
        execution = self.store.list_executions(task_id, limit=1)[0]
        self.store.record_execution(replace(execution, cancel_requested=True))
        try:
            run = self.query.get_run(execution.session_id, execution.run_id)
        except MissingRecordError:
            self.ledger.cancel_queued_input(execution.session_id, execution.run_id)
            self.store.record_execution(
                replace(execution, cancel_requested=True, status="interrupted")
            )
        else:
            self.settle(await self.runs.abort(run.session_id, run.run_id))
