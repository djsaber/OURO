import json
import sqlite3
from dataclasses import asdict, replace
from datetime import datetime

from ouro.kernel.errors import ConflictError, MissingRecordError, ToolResultContractError
from ouro.kernel.program import RUN_CODE_TOOL_NAME
from ouro.kernel.run import RunRecord
from ouro.kernel.submission import interrupted_call
from ouro.kernel.tool import (
    ToolAuthority,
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
        json.loads(row["host_json"]),
        ToolAuthority(**json.loads(row["authority_json"])),
    )


def load_call(
    db: sqlite3.Connection, sid: str, rid: str, key: tuple[str, str, int]
) -> ToolCallRecord | None:
    row = db.execute(
        "SELECT * FROM tool_calls WHERE "
        "(session_id,run_id,batch_id,tool_call_id,attempt)=(?,?,?,?,?)",
        (sid, rid, *key),
    ).fetchone()
    return _call(row) if row else None


def discard_progress(db: sqlite3.Connection, run: RunRecord) -> RunRecord:
    starts = abort_batch(db, run.session_id, run.run_id)
    cleared = run.checkpoint.clear_submission().add_tool_starts(starts)
    return run.with_checkpoint(cleared)


def abort_batch(db: sqlite3.Connection, sid: str, run_id: str) -> int:
    active = active_batch(db, sid, run_id, include_outcomes=False)
    if not active:
        return 0
    for call in active.calls:
        closed = interrupted_call(call)
        if closed != call:
            db.execute(
                "UPDATE tool_calls SET status=?,interaction_json=?,host_json=? WHERE "
                "(session_id,run_id,batch_id,tool_call_id,attempt)=(?,?,?,?,?)",
                (
                    closed.status,
                    encode(closed.interaction) if closed.interaction is not None else None,
                    encode(closed.host),
                    sid,
                    run_id,
                    *call.key,
                ),
            )
    db.execute("UPDATE runs SET active_batch_id=NULL WHERE run_id=?", (run_id,))
    return active.started_count


def _encode_return(value: object) -> str:
    try:
        return encode(value)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ToolResultContractError("tool returned invalid JSON data") from exc


def record_outcome(db: sqlite3.Connection, sid: str, rid: str, outcome: ToolOutcomeRecord) -> None:
    key = (sid, rid, outcome.batch_id, outcome.tool_call_id, outcome.attempt)
    existing = db.execute(
        "SELECT result_json,is_error,control_json,notice FROM tool_outcomes WHERE "
        "(session_id,run_id,batch_id,tool_call_id,attempt)=(?,?,?,?,?)",
        key,
    ).fetchone()
    if existing:
        if (
            json.loads(existing[0]),
            bool(existing[1]),
            json.loads(existing[2]) if existing[2] else None,
            existing[3],
        ) != (outcome.result, outcome.is_error, outcome.control, outcome.notice):
            raise ConflictError("tool outcome already recorded")
    else:
        db.execute(
            "INSERT INTO tool_outcomes VALUES (?,?,?,?,?,?,?,?,?)",
            (
                *key,
                _encode_return(outcome.result),
                outcome.is_error,
                _encode_return(outcome.control) if outcome.control else None,
                outcome.notice,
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
    complete_batch_id: str | None,
) -> None:
    batches = {c.batch_id for c in calls} | {o.batch_id for o in outcomes}
    current = db.execute("SELECT active_batch_id FROM runs WHERE run_id=?", (rid,)).fetchone()[0]
    parent = len(calls) == 1 and calls[0].host.get("program_parent") is True
    if parent and (
        current is not None
        or calls[0].tool_name != RUN_CODE_TOOL_NAME
        or complete_batch_id != calls[0].batch_id
    ):
        raise ConflictError("program publication requires a fresh terminal batch")
    if not parent and complete_batch_id is not None and complete_batch_id != current:
        raise ConflictError("expected active batch changed")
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
    observed = {o.key for o in outcomes}
    if len(observed) != len(outcomes):
        raise ConflictError("duplicate tool outcome")
    # Older ledger clients may submit an observation alone. Its business flag
    # never determines the execution status.
    supplied: dict[tuple[str, str, int], ToolCallRecord | None] = {c.key: c for c in calls}
    if len(supplied) != len(calls):
        raise ConflictError("duplicate tool call")
    for outcome in outcomes:
        supplied.setdefault(outcome.key, None)
    for call_key, call in supplied.items():
        key = (sid, rid, *call_key)
        previous_call = load_call(db, sid, rid, call_key)
        if call is None:
            if previous_call is None:
                raise MissingRecordError(call_key[1])
            call = replace(previous_call, status="completed")
        if call.key in observed and not call.host and call.status in {"running", "completed"}:
            call = replace(call, status="completed").with_host()
        if previous_call and previous_call.status in {
            "completed",
            "failed",
            "aborted",
            "unknown_outcome",
        }:
            if call != previous_call:
                raise ConflictError("tool call already settled")
            if call.key not in observed:
                continue
        validate_call_transition(call, previous_call, call.key in observed)
        arguments = encode(call.arguments)
        interaction = _encode_return(call.interaction) if call.interaction is not None else None
        host, authority = encode(call.host), encode(asdict(call.authority))
        started_at = stamp(call.started_at) if call.started_at is not None else None
        if previous_call:
            db.execute(
                "UPDATE tool_calls SET status=?,arguments_json=?,interaction_json=?,"
                "started_at=COALESCE(started_at,?),host_json=?,authority_json=? WHERE "
                "(session_id,run_id,batch_id,tool_call_id,attempt)=(?,?,?,?,?)",
                (call.status, arguments, interaction, started_at, host, authority, *key),
            )
        else:
            previous = db.execute(
                "SELECT max(attempt) FROM tool_calls WHERE session_id=? AND run_id=? "
                "AND batch_id=? AND tool_call_id=?",
                key[:-1],
            ).fetchone()[0]
            validate_attempt(call.attempt, previous)
            db.execute(
                "INSERT INTO tool_calls VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    *key,
                    call.seq,
                    call.tool_name,
                    arguments,
                    call.status,
                    interaction,
                    started_at,
                    host,
                    authority,
                ),
            )
    for outcome in outcomes:
        try:
            record_outcome(db, sid, rid, outcome)
        except sqlite3.IntegrityError as exc:
            # The executor submits a call with its return. Standalone ledger writes
            # retain the storage conflict contract.
            if (
                calls
                and exc.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY
                and outcome.resource_ids
            ):
                raise ToolResultContractError("tool referenced an unavailable resource") from exc
            raise
    if complete_batch_id is not None:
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
    return load_calls(db, sid, rid, batch_id=r[0], include_outcomes=include_outcomes)


def load_calls(
    db: sqlite3.Connection,
    sid: str,
    rid: str,
    *,
    batch_id: str | None = None,
    submission_id: str | None = None,
    parent_call_id: str | None = None,
    include_outcomes: bool = True,
) -> ToolBatchView:
    condition = "c.session_id=? AND c.run_id=?"
    key: tuple[object, ...] = (sid, rid)
    if batch_id:
        condition += " AND c.batch_id=?"
        key += (batch_id,)
    if submission_id is not None:
        condition += " AND json_extract(c.host_json,'$.submission_id')=?"
        key += (submission_id,)
    if parent_call_id is not None:
        condition += " AND json_extract(c.host_json,'$.parent_call_id')=?"
        key += (parent_call_id,)
    columns = ",o.result_json,o.is_error,o.control_json,o.notice" if include_outcomes else ""
    join = (
        " LEFT JOIN tool_outcomes o USING(session_id,run_id,batch_id,tool_call_id,attempt)"
        if include_outcomes
        else ""
    )
    rows = db.execute(
        f"SELECT c.*{columns} FROM tool_calls c{join} WHERE {condition} "
        "ORDER BY coalesce(json_extract(c.host_json,'$.step'),c.seq),c.attempt",
        key,
    ).fetchall()
    calls = tuple(_call(row) for row in rows)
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
            notice=row["notice"],
        )
        for row in rows
        if row["result_json"] is not None
    )
    return ToolBatchView(calls, outcomes)
