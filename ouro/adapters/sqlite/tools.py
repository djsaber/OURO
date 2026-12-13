import json
import sqlite3
from datetime import datetime

from ouro.kernel.errors import ConflictError
from ouro.kernel.tool import (
    ToolBatchView,
    ToolCallRecord,
    ToolOutcomeRecord,
    validate_attempt,
    validate_call_transition,
)

from .database import encode, required, stamp


def _call(row: sqlite3.Row) -> ToolCallRecord:
    return ToolCallRecord(
        row["batch_id"],
        row["tool_call_id"],
        row["seq"],
        row["tool_name"],
        json.loads(row["arguments_json"]),
        row["status"],
        row["attempt"],
        json.loads(row["interaction_json"]) if row["interaction_json"] else None,
        datetime.fromisoformat(row["started_at"]) if row["started_at"] else None,
    )


def abort_batch(db: sqlite3.Connection, sid: str, run_id: str) -> None:
    db.execute(
        "UPDATE tool_calls SET status='aborted' WHERE session_id=? AND run_id=? "
        "AND batch_id=(SELECT active_batch_id FROM runs WHERE run_id=?) "
        "AND status NOT IN ('completed','failed','aborted','unknown_outcome')",
        (sid, run_id, run_id),
    )
    db.execute("UPDATE runs SET active_batch_id=NULL WHERE run_id=?", (run_id,))


def record_outcome(db: sqlite3.Connection, sid: str, rid: str, outcome: ToolOutcomeRecord) -> None:
    key = (sid, rid, outcome.batch_id, outcome.tool_call_id, outcome.attempt)
    existing = db.execute(
        "SELECT result_json,is_error,control_json FROM tool_outcomes WHERE "
        "(session_id,run_id,batch_id,tool_call_id,attempt)=(?,?,?,?,?)",
        key,
    ).fetchone()
    if existing:
        if (
            json.loads(existing[0]),
            bool(existing[1]),
            json.loads(existing[2]) if existing[2] else None,
        ) != (outcome.result, outcome.is_error, outcome.control):
            raise ConflictError("tool outcome already recorded")
    else:
        db.execute(
            "INSERT INTO tool_outcomes VALUES (?,?,?,?,?,?,?,?)",
            (
                *key,
                encode(outcome.result),
                outcome.is_error,
                encode(outcome.control) if outcome.control else None,
            ),
        )
    refs = outcome.result.get("resource_refs")
    if isinstance(refs, list):
        db.executemany(
            "INSERT INTO outcome_resources VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING",
            [(*key, ref) for ref in refs],
        )


def save_calls(
    db: sqlite3.Connection,
    sid: str,
    rid: str,
    calls: tuple[ToolCallRecord, ...],
    outcomes: tuple[ToolOutcomeRecord, ...],
    *,
    publish: bool,
) -> None:
    batches = {c.batch_id for c in calls} | {o.batch_id for o in outcomes}
    current = db.execute("SELECT active_batch_id FROM runs WHERE run_id=?", (rid,)).fetchone()[0]
    if len(batches) > 1 or (current and batches and current not in batches):
        raise ConflictError("another tool batch is active")
    batch = next(iter(batches), current)
    if (
        current is None
        and batch is not None
        and db.execute(
            "SELECT 1 FROM tool_calls WHERE session_id=? AND run_id=? AND batch_id=? LIMIT 1",
            (sid, rid, batch),
        ).fetchone()
    ):
        raise ConflictError("batch already published")
    settling = {
        (o.tool_call_id, o.attempt): "failed" if o.is_error else "completed" for o in outcomes
    }
    for call in calls:
        key = (sid, rid, call.batch_id, call.tool_call_id, call.attempt)
        arguments = encode(call.arguments)
        interaction = encode(call.interaction) if call.interaction is not None else None
        old = db.execute(
            "SELECT c.*,s.started_at FROM tool_calls c LEFT JOIN tool_starts s "
            "USING(session_id,run_id,batch_id,tool_call_id,attempt) WHERE "
            "(c.session_id,c.run_id,c.batch_id,c.tool_call_id,c.attempt)=(?,?,?,?,?)",
            key,
        ).fetchone()
        previous_call = _call(old) if old else None
        validate_call_transition(
            call, previous_call, settling.get((call.tool_call_id, call.attempt))
        )
        if old:
            db.execute(
                "UPDATE tool_calls SET status=?,arguments_json=?,interaction_json=? WHERE "
                "(session_id,run_id,batch_id,tool_call_id,attempt)=(?,?,?,?,?)",
                (call.status, arguments, interaction, *key),
            )
        else:
            previous = db.execute(
                "SELECT c.attempt,c.status,o.is_error FROM tool_calls c LEFT JOIN tool_outcomes o "
                "USING(session_id,run_id,batch_id,tool_call_id,attempt) WHERE c.session_id=? "
                "AND c.run_id=? AND c.batch_id=? AND c.tool_call_id=? ORDER BY c.attempt "
                "DESC LIMIT 1",
                key[:-1],
            ).fetchone()
            validate_attempt(
                call.attempt,
                previous["attempt"] if previous else None,
                bool(previous and previous["is_error"]),
            )
            db.execute(
                "INSERT INTO tool_calls VALUES (?,?,?,?,?,?,?,?,?,?)",
                (*key, call.seq, call.tool_name, arguments, call.status, interaction),
            )
        if call.started_at is not None and not (previous_call and previous_call.started_at):
            db.execute(
                "INSERT INTO tool_starts VALUES (?,?,?,?,?,?)", (*key, stamp(call.started_at))
            )
    for outcome in outcomes:
        key = (sid, rid, outcome.batch_id, outcome.tool_call_id, outcome.attempt)
        record_outcome(db, sid, rid, outcome)
        affected = db.execute(
            "UPDATE tool_calls SET status=? WHERE (session_id,run_id,batch_id,"
            "tool_call_id,attempt)=(?,?,?,?,?) AND status NOT IN ('unknown_outcome','aborted')",
            ("failed" if outcome.is_error else "completed", *key),
        )
        if not affected.rowcount:
            raise ConflictError("cannot settle an aborted or unobserved tool call")
    if publish and batch:
        if db.execute(
            "SELECT 1 FROM tool_calls WHERE session_id=? AND run_id=? AND batch_id=? "
            "AND status NOT IN ('completed','failed','aborted','unknown_outcome') LIMIT 1",
            (sid, rid, batch),
        ).fetchone():
            raise ConflictError("cannot publish unfinished tool batch")
        batch = None
    db.execute("UPDATE runs SET active_batch_id=? WHERE run_id=?", (batch, rid))


def active_batch(
    db: sqlite3.Connection, sid: str, rid: str, *, include_outcomes: bool
) -> ToolBatchView | None:
    r = required(
        db.execute(
            "SELECT active_batch_id FROM runs WHERE run_id=? AND session_id=?", (rid, sid)
        ).fetchone(),
        rid,
    )
    if r[0] is None:
        return None
    key = (sid, rid, r[0])
    calls = tuple(
        _call(row)
        for row in db.execute(
            "SELECT c.*,s.started_at FROM tool_calls c LEFT JOIN tool_starts s "
            "USING(session_id,run_id,batch_id,tool_call_id,attempt) WHERE c.session_id=? AND "
            "c.run_id=? AND c.batch_id=? ORDER BY c.seq,c.attempt",
            key,
        )
    )
    if not include_outcomes:
        return ToolBatchView(calls, ())
    outcomes = tuple(
        ToolOutcomeRecord(
            row["batch_id"],
            row["tool_call_id"],
            row["attempt"],
            json.loads(row["result_json"]),
            bool(row["is_error"]),
            json.loads(row["control_json"]) if row["control_json"] else None,
        )
        for row in db.execute(
            "SELECT * FROM tool_outcomes WHERE session_id=? AND run_id=? AND batch_id=? "
            "ORDER BY tool_call_id,attempt",
            key,
        )
    )
    return ToolBatchView(calls, outcomes)
