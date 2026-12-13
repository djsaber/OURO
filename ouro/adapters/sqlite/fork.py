"""Copy a selected session history, its boundary states and its retained resource ownership."""

import json
import sqlite3
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path

from ouro.kernel.branch import branch_modes, select
from ouro.kernel.errors import ConflictError
from ouro.kernel.session import ActiveMode, SessionFork, SessionModeState
from ouro.kernel.values import new_id

from . import history, records
from .database import encode
from .resources import copy_resources


def copy_history(
    db: sqlite3.Connection, sid: str, fork: SessionFork, directory: Path, rollback: ExitStack
) -> None:
    source = records.session_row(db, fork.source_id)
    if source["kind"] != "primary" or fork.kind == "branch" and source["status"] == "running":
        raise ConflictError("A branch requires an available primary session")
    rows = list(
        db.execute(
            "SELECT m.*, (SELECT json_group_array(resource_id) FROM (SELECT resource_id "
            "FROM message_resources "
            "WHERE session_id=m.session_id AND message_id=m.message_id ORDER BY position)) "
            "AS resources_json "
            "FROM messages m WHERE session_id=? ORDER BY seq",
            (fork.source_id,),
        )
    )
    messages = [records.message(r) for r in rows]
    selected, extra_refs = select(messages, fork)
    end = len(selected)
    head = rows[end]["before_mode_version"] if end < len(rows) else source["mode_version"]
    versions = {r["before_mode_version"] for r in rows[:end]} | {head, source["mode_version"]}
    reset_tags: set[str] = set()
    states: dict[int, SessionModeState] = {}
    for version, data in db.execute(
        "SELECT version,modes_json FROM mode_versions WHERE session_id=? AND version IN "
        "(SELECT value FROM json_each(?))",
        (fork.source_id, encode(sorted(versions))),
    ):
        modes = SessionModeState(tuple(ActiveMode(**m) for m in json.loads(data)))
        states[version] = branch_modes(modes)
        for m in modes.modes:
            if m.branch_policy == "reset":
                reset_tags.update(m.projection_tags)
        if version:
            db.execute(
                "INSERT INTO mode_versions VALUES (?,?,?)",
                (sid, version, encode([asdict(m) for m in states[version].modes])),
            )
    history.install_modes(db, sid, states[head])
    retained = [
        m
        for m in selected
        if m.meta.get("semantic_tag") not in reset_tags
        and not (fork.kind == "side" and m.meta.get("incomplete"))
    ]
    if (
        fork.kind == "branch"
        and not fork.before_input
        and fork.point
        and not any(m.message_id == fork.point for m in retained)
    ):
        raise ConflictError("The selected projection is reset when branching")
    refs = set(extra_refs).union(*(m.resource_ids for m in retained))
    copy_resources(db, directory, rollback, fork.source_id, sid, refs)
    mapping = {}
    # An attachment receipt can precede the message that owns the input.
    inputs = {m.input_id: new_id() for m in retained if m.input_id}
    sequences = {}
    for seq, msg in enumerate(retained, 1):
        fresh = new_id("msg")
        mapping[msg.message_id] = fresh
        sequences[msg.seq] = seq
        meta = msg.meta | {"source_message_id": msg.message_id}
        if msg.run_id:
            meta["source_run_id"] = msg.run_id
        if msg.turn_id:
            meta["source_turn_id"] = msg.turn_id
        for field in ("attachment_message_id", "input_context_message_id"):
            if isinstance(value := meta.get(field), str):
                meta[field] = mapping[value]
        receipt = meta.get("attachment_receipt_for")
        if isinstance(receipt, str) and receipt in inputs:
            meta["attachment_receipt_for"] = inputs[receipt]
        iid = inputs[msg.input_id] if msg.input_id else None
        if iid:
            db.execute(
                "INSERT INTO queued_inputs SELECT "
                "?,?,seq,source,mode,owner_activation_id,NULL,NULL,'consumed',"
                "payload_json,NULL,created_at "
                "FROM queued_inputs WHERE session_id=? AND input_id=?",
                (iid, sid, fork.source_id, msg.input_id),
            )
        db.execute(
            "INSERT INTO messages SELECT "
            "?,?,?,NULL,NULL,role,kind,text_content,content_json,reasoning_text,"
            "continuation_json,?,?,before_mode_version,created_at "
            "FROM messages WHERE message_id=?",
            (sid, seq, fresh, encode(meta), iid, msg.message_id),
        )
        db.execute(
            "INSERT INTO message_resources SELECT ?,?,position,resource_id FROM "
            "message_resources WHERE session_id=? AND message_id=?",
            (sid, fresh, fork.source_id, msg.message_id),
        )
    active = source["active_compaction_id"]
    chain = []
    while active:
        row = db.execute(
            "SELECT * FROM compactions WHERE session_id=? AND compaction_id=?",
            (fork.source_id, active),
        ).fetchone()
        chain.append(row)
        active = row["previous_id"]
    compaction_id = None
    omitted = next((m.seq for m in selected if m.message_id not in mapping), None)
    source_sequences = {m.message_id: m.seq for m in selected}
    for row in reversed(chain):
        anchor = row["through_message_id"]
        if anchor not in mapping or omitted is not None and source_sequences[anchor] >= omitted:
            break
        fresh = new_id()
        boundary = max(
            (n for old, n in sequences.items() if old <= row["media_elided_through_seq"]), default=0
        )
        db.execute(
            "INSERT INTO compactions VALUES (?,?,0,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                fresh,
                sid,
                mapping[anchor],
                compaction_id,
                row["summary"],
                row["created_at"],
                boundary,
                row["trigger"],
                row["strategy_id"],
                row["model_route"],
                row["covered_message_count"],
                row["estimated_tokens_before"],
                row["metrics_after_json"],
                row["duration_seconds"],
            ),
        )
        compaction_id = fresh
    media = max(
        (n for old, n in sequences.items() if old <= source["media_elided_through_seq"]), default=0
    )
    last = retained[-1] if retained else None
    point = (
        last
        if fork.kind == "side" or fork.before_input
        else next((m for m in selected if m.message_id == fork.point), last)
    )
    db.execute(
        "INSERT INTO session_lineage VALUES (?,?,?,?,?,?,?)",
        (
            sid,
            fork.source_id,
            fork.kind,
            point.message_id if point else None,
            point.run_id if point else None,
            source["history_epoch"],
            last.seq if last else 0,
        ),
    )
    db.execute(
        "UPDATE sessions SET "
        "mode_version=?,last_message_id=?,active_compaction_id=?,media_elided_through_seq=? "
        "WHERE session_id=?",
        (head, mapping[last.message_id] if last else None, compaction_id, media, sid),
    )
