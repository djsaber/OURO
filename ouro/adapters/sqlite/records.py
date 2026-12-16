import json
import sqlite3
from dataclasses import asdict
from datetime import datetime

from ouro.kernel.context import CompactionRecord
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunBudget, RunRecord
from ouro.kernel.session import (
    ActiveMode,
    QueuedInput,
    SessionLineage,
    SessionMeta,
    SessionModeState,
    SessionSnapshot,
    SessionState,
    SessionUiMeta,
)

from .database import encode, required


def session_row(db: sqlite3.Connection, sid: str) -> sqlite3.Row:
    return required(db.execute("SELECT * FROM sessions WHERE session_id=?", (sid,)).fetchone(), sid)


def history_epoch(db: sqlite3.Connection, sid: str) -> int:
    return required(
        db.execute("SELECT history_epoch FROM sessions WHERE session_id=?", (sid,)).fetchone(), sid
    )[0]


def meta(row: sqlite3.Row) -> SessionMeta:
    reasoning = json.loads(row["reasoning_json"]) if row["reasoning_json"] is not None else {}
    if not isinstance(reasoning, dict):
        raise ValueError("Session reasoning must be an object")
    return SessionMeta(
        row["session_id"],
        row["kind"],
        row["root_session_id"],
        row["parent_session_id"],
        row["delegation_id"],
        row["workspace"],
        row["model_route"],
        reasoning,
        row["approval_mode"],
        row["interaction_mode"],
        datetime.fromisoformat(row["created_at"]),
        row["namespace"],
    )


def ui(row: sqlite3.Row) -> SessionUiMeta:
    tags = json.loads(row["tags_json"]) if row["tags_json"] is not None else []
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise ValueError("Session tags must be an array of strings")
    return SessionUiMeta(
        row["title"],
        row["title_source"],
        bool(row["pinned"]),
        bool(row["archived"]),
        tuple(tags),
    )


def modes(db: sqlite3.Connection, sid: str) -> SessionModeState:
    return SessionModeState(
        tuple(
            ActiveMode(
                r["mode_id"],
                r["owner_id"],
                r["activation_id"],
                r["exclusive_domain"],
                json.loads(r["state_json"]),
                r["revision"],
                r["branch_policy"],
                tuple(json.loads(r["projection_tags_json"])),
            )
            for r in db.execute(
                "SELECT * FROM session_modes WHERE session_id=? ORDER BY mode_id", (sid,)
            )
        )
    )


def snapshot(db: sqlite3.Connection, sid: str) -> SessionSnapshot:
    r = session_row(db, sid)
    state = SessionState(
        r["status"],
        r["active_run_id"],
        r["history_epoch"],
        r["last_message_id"],
        r["active_compaction_id"],
        datetime.fromisoformat(r["updated_at"]),
        r["media_elided_through_seq"],
        bool(r["queue_paused"]),
    )
    lineage = db.execute(
        "SELECT source_id,kind,fork_message_id,fork_run_id,source_epoch,source_seq FROM "
        "session_lineage WHERE session_id=?",
        (sid,),
    ).fetchone()
    return SessionSnapshot(
        meta(r), ui(r), state, modes(db, sid), SessionLineage(*lineage) if lineage else None
    )


def get_run(db: sqlite3.Connection, sid: str, rid: str) -> RunRecord:
    r = required(
        db.execute("SELECT * FROM runs WHERE session_id=? AND run_id=?", (sid, rid)).fetchone(), rid
    )
    return run_record(r)


def latest_agent_run(db: sqlite3.Connection, sid: str) -> sqlite3.Row | None:
    # Runs start serially within a session. Wall time can move backwards.
    return db.execute(
        "SELECT * FROM runs WHERE session_id=? AND kind='agent' ORDER BY rowid DESC LIMIT 1",
        (sid,),
    ).fetchone()


def run_record(r: sqlite3.Row) -> RunRecord:
    return RunRecord(
        r["session_id"],
        r["history_epoch"],
        r["run_id"],
        r["kind"],
        r["origin"],
        r["driver_id"],
        r["status"],
        r["suspend_reason"],
        r["termination_reason"],
        bool(r["abort_requested"]),
        RunBudget(**json.loads(r["budget_json"])) if r["budget_json"] else None,
        json.loads(r["checkpoint_json"]) if r["checkpoint_json"] else None,
        r["error"],
        datetime.fromisoformat(r["created_at"]),
        datetime.fromisoformat(r["updated_at"]),
    )


def budget_json(budget: RunBudget | None) -> str | None:
    return encode(asdict(budget)) if budget is not None else None


def queued(r: sqlite3.Row) -> QueuedInput:
    return QueuedInput(
        json.loads(r["payload_json"]),
        r["input_id"],
        r["source"],
        r["mode"],
        r["owner_activation_id"],
        r["history_epoch"],
        datetime.fromisoformat(r["created_at"]),
    )


# Keep the projection and its positional decoder together. A history page decodes
# every column of every row, and named sqlite3.Row lookups scan the column list.
MESSAGE_COLUMNS = """m.role,m.text_content,m.content_json,m.message_id,m.seq,m.run_id,
    m.turn_id,m.kind,m.reasoning_text,m.continuation_json,m.meta_json,m.input_id,
    (SELECT json_group_array(resource_id) FROM
        (SELECT resource_id FROM message_resources
         WHERE session_id=m.session_id AND message_id=m.message_id ORDER BY position)),
    m.created_at,m.before_mode_version"""


def message(r: sqlite3.Row) -> MessageRecord:
    (
        role,
        text,
        content,
        mid,
        seq,
        run,
        turn,
        kind,
        reasoning,
        continuation,
        meta_json,
        iid,
        resources,
        created,
        _,
    ) = r
    return MessageRecord(
        role,
        text if text is not None else json.loads(content),
        mid,
        seq,
        run,
        turn,
        kind,
        reasoning,
        json.loads(continuation) if continuation else None,
        json.loads(meta_json) if meta_json else {},
        iid,
        tuple(json.loads(resources)) if resources != "[]" else (),
        datetime.fromisoformat(created),
    )


def compaction(r: sqlite3.Row) -> CompactionRecord:
    return CompactionRecord(
        r["session_id"],
        r["history_epoch"],
        r["through_message_id"],
        r["summary"],
        r["compaction_id"],
        r["previous_id"],
        datetime.fromisoformat(r["created_at"]),
        r["media_elided_through_seq"],
        r["trigger"],
        r["strategy_id"],
        r["model_route"],
        r["covered_message_count"],
        r["estimated_tokens_before"],
        json.loads(r["metrics_after_json"]) if r["metrics_after_json"] is not None else None,
        r["duration_seconds"],
    )
