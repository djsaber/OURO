"""Snapshot target history and active receiver evidence under the same SQLite transaction."""

import json
import sqlite3
from itertools import chain

from ouro.kernel.exchange import SessionWindow, Watermarks, exchanges, watermarks
from ouro.kernel.session import SessionDetail
from ouro.kernel.values import JsonObject

from . import records


def shared_prefix(db: sqlite3.Connection, reader: SessionDetail, target_id: str) -> Watermarks:
    """Use the last surviving copy, even after a partial fork or receiver edit."""
    lineage = reader.lineage
    if not lineage or not lineage.source_seq:
        return Watermarks()
    direct = lineage.source_id == target_id
    row = db.execute(
        "SELECT original.seq FROM messages copy LEFT JOIN messages original "
        "ON original.session_id=? AND original.message_id=json_extract(copy.meta_json, ?) "
        "WHERE copy.session_id=? AND copy.seq<=? "
        "AND json_extract(copy.meta_json,'$.source_message_id') IS NOT NULL "
        "AND (? OR json_extract(copy.meta_json,'$.origin.session_id')=?) "
        "ORDER BY copy.seq DESC LIMIT 1",
        (
            target_id,
            "$.source_message_id" if direct else "$.origin.message_id",
            reader.meta.session_id,
            lineage.source_seq,
            direct,
            target_id,
        ),
    ).fetchone()
    if row is None:
        return Watermarks()
    if row[0] is None:
        return Watermarks(revised=True, notice_revised=True)
    return Watermarks(row[0], row[0])


def session_window(
    db: sqlite3.Connection,
    reader: SessionDetail,
    target_id: str,
    *,
    extra: tuple[JsonObject, ...] = (),
    explicit: bool = False,
    notice: bool = False,
) -> SessionWindow:
    target = records.snapshot(db, target_id)

    def boundary(session: SessionDetail) -> tuple[int, str] | None:
        if not session.state.active_compaction_id:
            return None
        row = db.execute(
            "SELECT m.seq,c.summary FROM compactions c JOIN messages m "
            "ON m.session_id=c.session_id AND m.message_id=c.through_message_id "
            "WHERE c.session_id=? AND c.compaction_id=?",
            (session.meta.session_id, session.state.active_compaction_id),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def matches(seq: int, mid: str) -> bool:
        return (
            db.execute(
                "SELECT 1 FROM messages WHERE session_id=? AND seq=? AND message_id=?",
                (target_id, seq, mid),
            ).fetchone()
            is not None
        )

    baseline = shared_prefix(db, reader, target_id)
    active = boundary(reader)
    rows = db.execute(
        "SELECT json_extract(meta_json,'$.session_observations') FROM messages "
        "WHERE session_id=? AND seq>? AND role IN ('harness','tool_result') "
        "AND json_type(meta_json,'$.session_observations')='array' ORDER BY seq",
        (reader.meta.session_id, active[0] if active else 0),
    )
    evidence = (item for row in rows for item in json.loads(row[0]))
    marks = watermarks(target_id, chain(evidence, extra), matches, baseline)
    after = 0 if explicit else marks.notified if notice else marks.delivered
    rows = db.execute(
        f"SELECT {records.MESSAGE_COLUMNS} FROM messages m WHERE session_id=? "
        "AND seq>? AND role IN ('user','assistant','tool_result') "
        "AND (? OR json_extract(meta_json,'$.source_message_id') IS NULL) ORDER BY seq",
        (target_id, after, target.side_owner is None),
    )
    groups = exchanges(records.message(r) for r in rows)
    return SessionWindow(target, marks, groups, None if notice else boundary(target))
