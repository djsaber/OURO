import json
import sqlite3
from dataclasses import asdict, replace
from datetime import datetime, time

from ouro.kernel.errors import ConflictError
from ouro.kernel.schedule import TaskSchedule
from ouro.kernel.task import (
    AgentTaskTarget,
    TaskExecution,
    TaskRecord,
    advance_execution,
    claim_occurrence,
)
from ouro.kernel.values import now

from .database import Database, encode, required, stamp

_TASK_VIEW = (
    "SELECT t.*,e.session_id,e.error FROM tasks t LEFT JOIN task_executions e "
    "ON t.last_execution_id=e.execution_id"
)


def _task(r: sqlite3.Row) -> TaskRecord:
    values = json.loads(r["schedule_json"])
    values["starts_at"] = datetime.fromisoformat(values["starts_at"])
    if values["ends_at"] is not None:
        values["ends_at"] = datetime.fromisoformat(values["ends_at"])
    values["at"] = time.fromisoformat(values["at"])
    values["weekdays"] = tuple(values["weekdays"])
    return TaskRecord(
        r["title"],
        TaskSchedule(**values),
        AgentTaskTarget(**json.loads(r["target_json"])),
        r["task_id"],
        r["revision"],
        bool(r["enabled"]),
        datetime.fromisoformat(r["next_run_at"]) if r["next_run_at"] else None,
        r["status"],
        r["active_execution_id"],
        r["last_execution_id"],
        datetime.fromisoformat(r["created_at"]),
        datetime.fromisoformat(r["updated_at"]),
        r["session_id"],
        r["error"],
    )


def _execution(r: sqlite3.Row) -> TaskExecution:
    return TaskExecution(
        r["task_id"],
        datetime.fromisoformat(r["scheduled_at"]),
        r["session_id"],
        r["run_id"],
        r["execution_id"],
        r["status"],
        json.loads(r["result_json"]) if r["result_json"] else None,
        r["task_revision"],
        datetime.fromisoformat(r["claimed_at"]),
        bool(r["cancel_requested"]),
        bool(r["awaiting_approval"]),
        r["error"],
        AgentTaskTarget(**json.loads(r["target_json"])),
        datetime.fromisoformat(r["ended_at"]) if r["ended_at"] else None,
    )


def _schedule_data(schedule: TaskSchedule) -> str:
    return encode(
        asdict(schedule)
        | {
            "starts_at": stamp(schedule.starts_at),
            "ends_at": stamp(schedule.ends_at) if schedule.ends_at else None,
            "at": schedule.at.isoformat(),
        }
    )


class Tasks:
    def __init__(self, database: Database) -> None:
        self.db = database

    def create_task(self, task: TaskRecord) -> TaskRecord:
        if task.revision != 0 or task.active_execution_id or task.last_execution_id:
            raise ConflictError("new task requires revision zero")
        with self.db.transaction(write=True) as db:
            db.execute(
                "INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,NULL,NULL,?,?)",
                (
                    task.task_id,
                    task.title,
                    _schedule_data(task.schedule),
                    encode(asdict(task.target)),
                    0,
                    task.enabled,
                    stamp(task.next_run_at) if task.next_run_at else None,
                    task.status,
                    stamp(task.created_at),
                    stamp(task.updated_at),
                ),
            )
        return task

    def get_task(self, task_id: str) -> TaskRecord:
        with self.db.transaction() as db:
            return _task(
                required(
                    db.execute(_TASK_VIEW + " WHERE t.task_id=?", (task_id,)).fetchone(),
                    task_id,
                )
            )

    def list_tasks(self, *, limit: int | None = None, offset: int = 0) -> list[TaskRecord]:
        if offset < 0 or limit is not None and limit < 1:
            raise ValueError("invalid task page")
        with self.db.transaction() as db:
            return [
                _task(r)
                for r in db.execute(
                    _TASK_VIEW + " ORDER BY t.created_at DESC,t.task_id LIMIT ? OFFSET ?",
                    (-1 if limit is None else limit, offset),
                )
            ]

    def active_execution(self, run_id: str) -> TaskExecution | None:
        with self.db.transaction() as db:
            row = db.execute(
                "SELECT e.* FROM task_executions e JOIN tasks t ON "
                "t.active_execution_id=e.execution_id AND t.task_id=e.task_id "
                "WHERE e.run_id=?",
                (run_id,),
            ).fetchone()
            return _execution(row) if row else None

    def counts(self) -> dict[str, int]:
        with self.db.transaction() as db:
            return dict(
                db.execute(
                    "SELECT status,COUNT(*) FROM tasks GROUP BY status "
                    "UNION ALL SELECT 'awaiting_approval',COUNT(*) FROM tasks t "
                    "JOIN task_executions e ON t.active_execution_id=e.execution_id "
                    "WHERE t.status='paused' AND e.awaiting_approval=1 "
                    "UNION ALL SELECT status||'_executions',COUNT(*) FROM task_executions "
                    "WHERE ended_at IS NOT NULL AND status IN ('completed','failed') "
                    "GROUP BY status"
                )
            )

    def save_task(self, task: TaskRecord) -> TaskRecord:
        with self.db.transaction(write=True) as db:
            current = _task(
                required(
                    db.execute(_TASK_VIEW + " WHERE t.task_id=?", (task.task_id,)).fetchone(),
                    task.task_id,
                )
            )
            if (task.active_execution_id, task.last_execution_id) != (
                current.active_execution_id,
                current.last_execution_id,
            ) or (current.active_execution_id is not None and current.status != task.status):
                raise ConflictError("configuration cannot change execution ownership")
            at = now()
            updated = db.execute(
                "UPDATE tasks SET title=?,schedule_json=?,target_json=?,revision=revision+1,"
                "enabled=?,next_run_at=?,status=?,updated_at=? WHERE task_id=? AND revision=?",
                (
                    task.title,
                    _schedule_data(task.schedule),
                    encode(asdict(task.target)),
                    task.enabled,
                    stamp(task.next_run_at) if task.next_run_at else None,
                    task.status,
                    stamp(at),
                    task.task_id,
                    task.revision,
                ),
            )
            if updated.rowcount != 1:
                raise ConflictError("stale task revision")
            return replace(task, revision=task.revision + 1, updated_at=at)

    def delete_task(self, task_id: str, *, expected_revision: int | None = None) -> None:
        with self.db.transaction(write=True) as db:
            current = required(
                db.execute(
                    "SELECT active_execution_id,revision FROM tasks WHERE task_id=?", (task_id,)
                ).fetchone(),
                task_id,
            )
            if expected_revision is not None and current["revision"] != expected_revision:
                raise ConflictError("stale task revision")
            if current["active_execution_id"]:
                raise ConflictError("task has an active execution")
            db.execute("DELETE FROM tasks WHERE task_id=?", (task_id,))

    def record_execution(self, execution: TaskExecution) -> None:
        with self.db.transaction(write=True) as db:
            e = execution
            task = _task(
                required(
                    db.execute(_TASK_VIEW + " WHERE t.task_id=?", (e.task_id,)).fetchone(),
                    e.task_id,
                )
            )
            existing = db.execute(
                "SELECT * FROM task_executions WHERE execution_id=?", (e.execution_id,)
            ).fetchone()
            result = encode(e.result) if e.result is not None else None
            if existing:
                old = _execution(existing)
                at = now()
                updated, e = advance_execution(task, old, e, at)
                if e == old:
                    return
                db.execute(
                    "UPDATE task_executions SET status=?,result_json=?,cancel_requested=?,"
                    "awaiting_approval=?,error=?,ended_at=? WHERE execution_id=?",
                    (
                        e.status,
                        result,
                        e.cancel_requested,
                        e.awaiting_approval,
                        e.error,
                        stamp(e.ended_at) if e.ended_at else None,
                        e.execution_id,
                    ),
                )
                db.execute(
                    "UPDATE tasks SET status=?,active_execution_id=?,updated_at=?,"
                    "revision=revision+1 "
                    "WHERE task_id=?",
                    (updated.status, updated.active_execution_id, stamp(at), e.task_id),
                )
            else:
                updated = claim_occurrence(task, e)
                db.execute(
                    "INSERT INTO task_executions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        e.execution_id,
                        e.task_id,
                        stamp(e.scheduled_at),
                        e.session_id,
                        e.run_id,
                        e.status,
                        result,
                        e.task_revision,
                        stamp(e.claimed_at),
                        e.cancel_requested,
                        e.awaiting_approval,
                        e.error,
                        encode(asdict(task.target)),
                        None,
                    ),
                )
                db.execute(
                    "UPDATE tasks SET next_run_at=?,active_execution_id=?,last_execution_id=?,"
                    "status=?,updated_at=?,revision=revision+1 WHERE task_id=?",
                    (
                        stamp(updated.next_run_at) if updated.next_run_at else None,
                        e.execution_id,
                        e.execution_id,
                        e.status,
                        stamp(e.claimed_at),
                        e.task_id,
                    ),
                )

    def list_executions(self, task_id: str, *, limit: int = 50) -> list[TaskExecution]:
        if limit < 1:
            raise ValueError("limit must be positive")
        with self.db.transaction() as db:
            return [
                _execution(r)
                for r in db.execute(
                    "SELECT * FROM task_executions WHERE task_id=? "
                    "ORDER BY scheduled_at DESC LIMIT ?",
                    (task_id, limit),
                )
            ]
