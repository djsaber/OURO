import json
import sqlite3
from collections import defaultdict

from ouro.kernel.context import CompactionRecord
from ouro.kernel.errors import ConflictError, MissingRecordError
from ouro.kernel.message import ExchangeKey, MessageRecord, pending_requests
from ouro.kernel.session import (
    ModeMutation,
    SessionModeState,
    TruncationResult,
    input_title,
)
from ouro.kernel.session_context import consume_inputs, session_targets
from ouro.kernel.values import now

from . import records
from .database import encode, stamp
from .exchange import session_window
from .tools import discard_progress


def change_modes(
    db: sqlite3.Connection, sid: str, changes: tuple[ModeMutation, ...]
) -> SessionModeState:
    before = records.modes(db, sid)
    after = before.apply(changes)
    if before != after:
        released = {m.release_activation for m in changes if m.release_activation}
        if released:
            db.executemany(
                "UPDATE queued_inputs SET status='cancelled' WHERE session_id=? "
                "AND owner_activation_id=? AND status='pending'",
                ((sid, identity) for identity in released),
            )
        version: int | None
        if after.modes:
            version = db.execute(
                "SELECT COALESCE(MAX(version),0)+1 FROM mode_versions WHERE session_id=?", (sid,)
            ).fetchone()[0]
            db.execute(
                "INSERT INTO mode_versions VALUES (?,?,?)",
                (sid, version, records.encode_mode_snapshot(after)),
            )
        else:
            version = None
        db.execute(
            "UPDATE sessions SET mode_version=?,updated_at=? WHERE session_id=?",
            (version, stamp(now()), sid),
        )
    return after


def append_step(
    db: sqlite3.Connection,
    sid: str,
    rid: str,
    messages: tuple[MessageRecord, ...],
    changes: tuple[ModeMutation, ...],
) -> None:
    by_message = defaultdict(list)
    for mutation in changes:
        by_message[mutation.after_message_id].append(mutation)
    if messages:
        user_inputs = [
            m for m in messages if m.input_id and m.meta.get("session_input_source") == "user"
        ]
        seq, version, title, title_source, side = db.execute(
            "SELECT (SELECT COALESCE(MAX(seq),0) FROM messages WHERE session_id=?),"
            "mode_version,title,title_source,CASE WHEN ? THEN EXISTS("
            "SELECT 1 FROM session_lineage WHERE session_id=s.session_id AND kind='side') END "
            "FROM sessions s WHERE session_id=?",
            (sid, bool(user_inputs), sid),
        ).fetchone()

        step = iter(messages)
        if side or any(session_targets(m) for m in user_inputs):
            reader = records.snapshot(db, sid)
            step = consume_inputs(
                reader,
                messages,
                lambda target, notice: session_window(
                    db, reader, target, notice=notice, preview=True
                ),
            )
        for msg in step:
            seq += 1
            if msg.run_id not in (None, rid) or msg.seq not in (0, seq):
                raise ConflictError("message does not belong to this run or sequence")
            if (
                msg.input_id is not None
                and not db.execute(
                    "SELECT 1 FROM queued_inputs WHERE input_id=? AND session_id=? "
                    "AND consumed_by_run_id=?",
                    (msg.input_id, sid, rid),
                ).fetchone()
            ):
                raise ConflictError("message input was not consumed by this run")
            text = isinstance(msg.content, str)
            db.execute(
                "INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    seq,
                    msg.message_id,
                    rid,
                    msg.turn_id,
                    msg.role,
                    msg.content if text else None,
                    None if text else encode(msg.content),
                    msg.reasoning_text,
                    encode(msg.continuation) if msg.continuation is not None else None,
                    records.encode_message_meta(msg.content, msg.meta),
                    msg.input_id,
                    version,
                    stamp(msg.created_at),
                ),
            )
            if msg.resource_ids:
                db.executemany(
                    "INSERT INTO message_resources VALUES (?,?,?,?)",
                    ((sid, msg.message_id, i, key) for i, key in enumerate(msg.resource_ids)),
                )
            if msg.message_id in by_message:
                change_modes(db, sid, tuple(by_message.pop(msg.message_id)))
                version = db.execute(
                    "SELECT mode_version FROM sessions WHERE session_id=?", (sid,)
                ).fetchone()[0]
        if title_source == "placeholder" and (derived := input_title(messages)):
            title, title_source = derived, "fallback"
        db.execute(
            "UPDATE sessions SET last_message_id=?,last_activity_at=?,title=?,title_source=? "
            "WHERE session_id=?",
            (messages[-1].message_id, stamp(now()), title, title_source, sid),
        )
    if trailing := by_message.pop(None, []):
        change_modes(db, sid, tuple(trailing))
    if by_message:
        raise ConflictError("mode change references a message outside this step")


def pending_exchanges(
    db: sqlite3.Connection,
    sid: str,
    *,
    run_id: str | None = None,
    through: int | None = None,
) -> dict[ExchangeKey, MessageRecord]:
    clause = (
        "m.session_id=? AND m.role IN ('assistant','tool_result') AND m.content_json IS NOT NULL"
    )
    args: list[str | int] = [sid]
    if run_id is not None:
        clause += " AND m.run_id=?"
        args.append(run_id)
    if through is not None:
        clause += " AND m.seq<=?"
        args.append(through)
    rows = db.execute(
        f"SELECT {records.MESSAGE_COLUMNS} FROM messages m WHERE {clause} ORDER BY m.seq", args
    )
    return pending_requests(records.message(row) for row in rows)


def truncate(db: sqlite3.Connection, sid: str, before: str, expected: str) -> TruncationResult:
    session = records.session_row(db, sid)
    if session["last_message_id"] != expected or session["status"] == "running":
        raise ConflictError("history head changed or execution is active")
    target = db.execute(
        "SELECT seq,before_mode_version,input_id FROM messages WHERE session_id=? AND message_id=?",
        (sid, before),
    ).fetchone()
    if target is None:
        raise MissingRecordError(before)
    cut, version, input_id = target
    while input_id and cut > 1:
        receipt = db.execute(
            "SELECT seq,before_mode_version,message_id FROM messages WHERE session_id=? AND seq=? "
            "AND COALESCE(json_extract(meta_json,'$.attachment_receipt_for'),"
            "json_extract(meta_json,'$.session_receipt_for'))=?",
            (sid, cut - 1, input_id),
        ).fetchone()
        if not receipt:
            break
        cut, version, before = receipt
    if pending_exchanges(db, sid, through=cut - 1):
        raise ConflictError("Incomplete tool exchange. Undo the whole exchange instead.")
    removed = db.execute("DELETE FROM messages WHERE session_id=? AND seq>=?", (sid, cut)).rowcount
    last = db.execute(
        "SELECT message_id FROM messages WHERE session_id=? ORDER BY seq DESC LIMIT 1", (sid,)
    ).fetchone()
    head = last[0] if last else None
    active = db.execute(
        "WITH RECURSIVE lineage(id,depth) AS (SELECT ?,0 UNION ALL "
        "SELECT c.previous_id,depth+1 FROM lineage JOIN compactions c ON c.compaction_id=id "
        "WHERE c.previous_id IS NOT NULL) SELECT id FROM lineage JOIN compactions c "
        "ON c.compaction_id=id JOIN messages m ON m.session_id=c.session_id AND "
        "m.message_id=c.through_message_id WHERE m.session_id=? ORDER BY depth LIMIT 1",
        (session["active_compaction_id"], sid),
    ).fetchone()
    epoch = session["history_epoch"] + 1
    at = stamp(now())
    for row in db.execute(
        "SELECT * FROM runs WHERE session_id=? AND history_epoch=? "
        "AND (active_batch_id IS NOT NULL "
        "OR json_extract(checkpoint_json,'$.submission') IS NOT NULL)",
        (sid, session["history_epoch"]),
    ).fetchall():
        discarded = discard_progress(db, records.run_record(row))
        db.execute(
            "UPDATE runs SET checkpoint_json=? WHERE run_id=?",
            (encode(discarded.checkpoint) if discarded.checkpoint else None, discarded.run_id),
        )
    db.execute(
        "UPDATE runs SET status='terminated',termination_reason='aborted',"
        "suspend_reason=NULL,updated_at=? WHERE session_id=? "
        "AND run_id=? AND status='suspended'",
        (at, sid, session["active_run_id"]),
    )
    db.execute(
        "UPDATE sessions SET queue_paused=1,history_epoch=?,mode_version=?,last_message_id=?,"
        "active_compaction_id=?,media_elided_through_seq=MIN(media_elided_through_seq,?),"
        "status='idle',active_run_id=NULL,updated_at=?,last_activity_at=? WHERE session_id=?",
        (epoch, version, head, active[0] if active else None, cut - 1, at, at, sid),
    )
    db.execute(
        "UPDATE queued_inputs SET status='cancelled' WHERE session_id=? "
        "AND status IN ('pending','held') AND "
        "(history_epoch IS NOT NULL OR source IN ('plugin','delegation') OR "
        "owner_activation_id IS NOT NULL)",
        (sid,),
    )
    state = SessionModeState() if version is None else records.modes(db, sid)
    return TruncationResult(before, head, removed, epoch, state)


def compact(db: sqlite3.Connection, sid: str, item: CompactionRecord) -> None:
    s = records.session_row(db, sid)
    if (sid, s["history_epoch"], s["active_compaction_id"]) != (
        item.session_id,
        item.history_epoch,
        item.previous_id,
    ):
        raise ConflictError("stale compaction lineage")
    through = db.execute(
        "SELECT seq FROM messages WHERE session_id=? AND message_id=?",
        (sid, item.through_message_id),
    ).fetchone()
    if not through:
        raise MissingRecordError(item.through_message_id)
    if pending_exchanges(db, sid, through=through[0]):
        raise ConflictError("cannot compact an incomplete tool exchange")
    db.execute(
        "INSERT INTO compactions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            item.compaction_id,
            sid,
            item.history_epoch,
            item.through_message_id,
            item.previous_id,
            item.summary,
            stamp(item.created_at),
            item.media_elided_through_seq,
            item.trigger,
            item.strategy_id,
            item.model_route,
            item.covered_message_count,
            item.estimated_tokens_before,
            json.dumps(item.metrics_after) if item.metrics_after is not None else None,
            item.duration_seconds,
        ),
    )
    db.execute(
        "UPDATE sessions SET active_compaction_id=?,media_elided_through_seq=?,updated_at=? "
        "WHERE session_id=?",
        (item.compaction_id, item.media_elided_through_seq, stamp(now()), sid),
    )
