import json
import sqlite3
from dataclasses import asdict, replace

from ouro.kernel.delegation import DelegatedAuthority, DelegationRecord
from ouro.kernel.errors import ConflictError, PersistenceError
from ouro.kernel.run import RunBudget, RunRecord
from ouro.kernel.session import QueuedInput

from .database import Database, encode, required
from .ledger import enqueue
from .records import budget_json, get_run, snapshot
from .resources import copy_resources, resource_transaction


def _record(r: sqlite3.Row) -> DelegationRecord:
    authority = json.loads(r["authority_json"])
    authority["effective_tools"] = tuple(authority["effective_tools"])
    result = None
    if r["result_json"] is not None:
        result = json.loads(r["result_json"])
        if not isinstance(result, dict):
            raise PersistenceError(f"Unreadable delegation {r['delegation_id']}")
    return DelegationRecord(
        r["root_session_id"],
        r["parent_session_id"],
        r["parent_run_id"],
        r["idempotency_key"],
        r["task"],
        json.loads(r["definition_json"]),
        r["delegation_id"],
        r["execution_mode"],
        RunBudget(**json.loads(r["budget_json"])) if r["budget_json"] else None,
        r["child_session_id"],
        r["status"],
        result,
        r["revision"],
        DelegatedAuthority(**authority),
        r["parent_batch_id"],
        r["parent_tool_call_id"],
        bool(r["closed"]),
    )


class Delegations:
    def __init__(self, database: Database) -> None:
        self.db = database

    def share_resources(self, source: str, target: str, ids: tuple[str, ...]) -> None:
        if not ids:
            return
        with resource_transaction(self.db) as (db, rollback):
            owned = db.execute(
                "SELECT 1 FROM delegations WHERE "
                "(parent_session_id=? AND child_session_id=?) OR "
                "(parent_session_id=? AND child_session_id=?)",
                (source, target, target, source),
            ).fetchone()
            if not owned:
                raise ConflictError("resource transfer requires a parent and its child")
            copy_resources(db, self.db.home / "resources", rollback, source, target, ids)

    def create_delegation(self, record: DelegationRecord) -> DelegationRecord:
        with self.db.transaction(write=True) as db:
            r = db.execute(
                "SELECT * FROM delegations WHERE root_session_id=? AND idempotency_key=?",
                (record.root_session_id, record.idempotency_key),
            ).fetchone()
            if r:
                prior = _record(r)
                if prior.request_identity() != record.request_identity():
                    raise ConflictError("idempotency key names a different delegation")
                return prior
            snapshot(db, record.parent_session_id).require_delegation_parent()
            if record.revision != 0:
                raise ConflictError("new delegation requires revision zero")
            db.execute(
                "INSERT INTO delegations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    record.delegation_id,
                    record.root_session_id,
                    record.parent_session_id,
                    record.parent_run_id,
                    record.idempotency_key,
                    record.task,
                    encode(record.definition),
                    record.execution_mode,
                    budget_json(record.budget),
                    record.child_session_id,
                    record.status,
                    encode(record.result) if record.result is not None else None,
                    record.revision,
                    encode(asdict(record.authority)),
                    record.parent_batch_id,
                    record.parent_tool_call_id,
                    record.closed,
                ),
            )
            return record

    def get_delegation(self, delegation_id: str) -> DelegationRecord:
        with self.db.transaction() as db:
            try:
                row = db.execute(
                    "SELECT * FROM delegations WHERE delegation_id=?", (delegation_id,)
                ).fetchone()
                return _record(required(row, delegation_id))
            except sqlite3.OperationalError as exc:
                if "decode" not in str(exc):
                    raise
                raise PersistenceError(f"Unreadable delegation {delegation_id}") from exc
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise PersistenceError(f"Unreadable delegation {delegation_id}") from exc

    def pending_delegations(self, root_session_id: str | None) -> list[str]:
        scope = " AND d.root_session_id=?" if root_session_id is not None else ""
        with self.db.transaction() as db:
            return [
                r[0]
                for r in db.execute(
                    "SELECT d.delegation_id FROM delegations d WHERE (d.status='requested' OR "
                    "(COALESCE(CASE WHEN json_valid(d.result_json) THEN "
                    "json_extract(d.result_json,'$.delivered') END,0)=0 AND EXISTS "
                    "(SELECT 1 FROM runs r WHERE r.run_id=d.delegation_id "
                    "AND r.status IN ('completed','terminated'))))" + scope + " ORDER BY d.rowid",
                    (root_session_id,) if root_session_id is not None else (),
                )
            ]

    def list_delegations(
        self, root_session_id: str, *, parent_run_id: str | None = None
    ) -> list[DelegationRecord]:
        with self.db.transaction() as db:
            sql = "SELECT * FROM delegations WHERE root_session_id=?"
            args = (root_session_id,) if parent_run_id is None else (root_session_id, parent_run_id)
            if parent_run_id is not None:
                sql += " AND parent_run_id=?"
            return [_record(r) for r in db.execute(sql + " ORDER BY rowid", args)]

    def undelivered_followups(self, root_session_id: str | None) -> list[tuple[str, RunRecord]]:
        with self.db.transaction() as db:
            scope = "d.root_session_id=? AND " if root_session_id is not None else ""
            rows = db.execute(
                "SELECT d.delegation_id,r.session_id,r.run_id FROM delegations d "
                "JOIN runs r ON r.session_id=d.child_session_id "
                "JOIN runs p ON p.run_id=d.parent_run_id "
                f"WHERE {scope}r.kind='agent' AND r.status IN ('completed','terminated') "
                "AND (r.run_id<>d.delegation_id OR json_extract(r.checkpoint_json,'$.delivery_id') "
                "IS NOT NULL) AND p.status<>'terminated' AND NOT EXISTS "
                "(SELECT 1 FROM queued_inputs q WHERE q.input_id=COALESCE("
                "json_extract(r.checkpoint_json,'$.delivery_id'), 'delivery/' || r.run_id)) "
                "ORDER BY r.rowid",
                (root_session_id,) if root_session_id is not None else (),
            )
            return [(row[0], get_run(db, row[1], row[2])) for row in rows]

    def find_by_idempotency(self, root_session_id: str, key: str) -> DelegationRecord | None:
        with self.db.transaction() as db:
            r = db.execute(
                "SELECT * FROM delegations WHERE root_session_id=? AND idempotency_key=?",
                (root_session_id, key),
            ).fetchone()
            return _record(r) if r else None

    def update_delegation(
        self, record: DelegationRecord, *, expected_rev: int, delivery: QueuedInput | None = None
    ) -> DelegationRecord:
        with self.db.transaction(write=True) as db:
            prior = _record(
                required(
                    db.execute(
                        "SELECT * FROM delegations WHERE delegation_id=?", (record.delegation_id,)
                    ).fetchone(),
                    record.delegation_id,
                )
            )
            if prior.revision != expected_rev or record.revision != expected_rev:
                raise ConflictError("stale delegation revision")
            if prior.request_identity() != record.request_identity() or (
                prior.child_session_id is not None
                and prior.child_session_id != record.child_session_id
            ):
                raise ConflictError("delegation target changed")
            db.execute(
                "UPDATE delegations SET child_session_id=?,status=?,result_json=?,"
                "closed=?,revision=revision+1 "
                "WHERE delegation_id=?",
                (
                    record.child_session_id,
                    record.status,
                    encode(record.result) if record.result is not None else None,
                    record.closed,
                    record.delegation_id,
                ),
            )
            if delivery is not None:
                enqueue(db, record.parent_session_id, delivery)
            return replace(record, revision=expected_rev + 1)
