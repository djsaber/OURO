import json
import sqlite3
from dataclasses import asdict, fields
from datetime import datetime

from ouro.kernel.context import CompactionRecord
from ouro.kernel.errors import ConflictError
from ouro.kernel.message import ContentBlock, MessageRecord, input_receipt_for, normalize_receipt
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
from ouro.kernel.values import JsonObject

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
        bool(row["unattended"]),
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


_MODE_FIELDS = tuple(f.name for f in fields(ActiveMode))


def encode_mode_snapshot(state: SessionModeState) -> str:
    if not state.modes:
        raise ValueError("Empty mode state has no snapshot")
    # Serialization is immediate. Avoid recursively copying each mode's JSON state.
    return encode([{k: getattr(mode, k) for k in _MODE_FIELDS} for mode in state.modes])


def decode_mode_snapshot(raw: str) -> SessionModeState:
    items = json.loads(raw)
    if not isinstance(items, list) or not items:
        raise ValueError("Mode snapshot must be a non-empty array")
    try:
        return SessionModeState(tuple(ActiveMode(**entry) for entry in items))
    except (TypeError, ConflictError) as exc:
        raise ValueError("Invalid mode snapshot") from exc


LINEAGE_COLUMNS = """l.source_id,l.kind AS fork_kind,l.fork_message_id,l.fork_run_id,
    l.source_epoch,l.source_seq"""
_SESSION_MODES = """FROM sessions s LEFT JOIN mode_versions mv
    ON mv.session_id=s.session_id AND mv.version=s.mode_version"""


def lineage(row: sqlite3.Row) -> SessionLineage | None:
    if row["source_id"] is None:
        return None
    return SessionLineage(
        row["source_id"],
        row["fork_kind"],
        row["fork_message_id"],
        row["fork_run_id"],
        row["source_epoch"],
        row["source_seq"],
    )


def _active_modes(row: sqlite3.Row) -> SessionModeState:
    if row["mode_version"] is None:
        return SessionModeState()
    if row["modes_json"] is None:
        raise ValueError("Missing active mode snapshot")
    return decode_mode_snapshot(row["modes_json"])


def modes(db: sqlite3.Connection, sid: str) -> SessionModeState:
    row = db.execute(
        f"SELECT s.mode_version,mv.modes_json {_SESSION_MODES} WHERE s.session_id=?", (sid,)
    ).fetchone()
    return _active_modes(required(row, sid))


def snapshot(db: sqlite3.Connection, sid: str) -> SessionSnapshot:
    r = required(
        db.execute(
            f"SELECT s.*,mv.modes_json,{LINEAGE_COLUMNS} {_SESSION_MODES} "
            "LEFT JOIN session_lineage l ON l.session_id=s.session_id WHERE s.session_id=?",
            (sid,),
        ).fetchone(),
        sid,
    )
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
    return SessionSnapshot(meta(r), ui(r), state, _active_modes(r), lineage(r))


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
    m.turn_id,m.reasoning_text,m.continuation_json,m.meta_json,m.input_id,
    (SELECT json_group_array(resource_id) FROM
        (SELECT resource_id FROM message_resources
         WHERE session_id=m.session_id AND message_id=m.message_id ORDER BY position)),
    m.created_at,m.before_mode_version"""


_INPUT_ELIDED = "_input_elided"
# For short prompts, parsing the duplicate is cheaper than rebuilding the input.
_MIN_ELIDED_CHARS = 512


def _single_text(content: object) -> str | None:
    """Only a plain text block without extra fields can be reconstructed."""
    if (
        isinstance(content, list)
        and len(content) == 1
        and isinstance(block := content[0], dict)
        and len(block) == 2
        and block.get("type") == "text"
        and isinstance(text := block.get("text"), str)
    ):
        return text
    return None


def encode_message_meta(content: str | list[ContentBlock], meta: JsonObject) -> str | None:
    if not meta:
        return None
    if _INPUT_ELIDED in meta:
        # Escape caller data even when its value looks like a storage marker.
        return encode({**meta, _INPUT_ELIDED: {"value": meta[_INPUT_ELIDED]}})
    body = meta.get("input")
    if not isinstance(body, dict) or input_receipt_for(meta) is not None:
        return encode(meta)
    if isinstance(content, str):
        if len(content) < _MIN_ELIDED_CHARS or "content" in body or body.get("text") != content:
            return encode(meta)
        marker = "text"
    else:
        text = _single_text(content)
        if text is None or len(text) < _MIN_ELIDED_CHARS:
            return encode(meta)
        if body.get("content") != content or body.get("text", text) != text:
            return encode(meta)
        marker = "text_and_content" if "text" in body else "content"
    trimmed = body.copy()
    trimmed.pop("text", None)
    trimmed.pop("content", None)
    return encode({**meta, "input": trimmed, _INPUT_ELIDED: marker})


def decode_message_meta(content: object, meta: JsonObject) -> JsonObject:
    """Restore the input in a freshly decoded metadata object."""
    normalize_receipt(meta)
    if _INPUT_ELIDED not in meta:
        return meta
    marker = meta.pop(_INPUT_ELIDED)
    if isinstance(marker, dict) and marker.keys() == {"value"}:
        meta[_INPUT_ELIDED] = marker["value"]
        return meta
    body = meta.get("input")
    if not isinstance(body, dict) or "text" in body or "content" in body:
        raise ValueError("Invalid elided message input")
    if marker == "text" and isinstance(content, str):
        body["text"] = content
    elif marker in ("content", "text_and_content") and (text := _single_text(content)) is not None:
        body["content"] = [{"type": "text", "text": text}]
        if marker == "text_and_content":
            body["text"] = text
    else:
        raise ValueError("Elided input does not match message content")
    return meta


def message(r: sqlite3.Row) -> MessageRecord:
    (
        role,
        text,
        content,
        mid,
        seq,
        run,
        turn,
        reasoning,
        continuation,
        meta_json,
        iid,
        resources,
        created,
        _,
    ) = r
    parsed = text if text is not None else json.loads(content)
    return MessageRecord(
        role,
        parsed,
        mid,
        seq,
        run,
        turn,
        reasoning,
        json.loads(continuation) if continuation else None,
        decode_message_meta(parsed, json.loads(meta_json)) if meta_json else {},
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
