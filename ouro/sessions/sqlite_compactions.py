from __future__ import annotations

import sqlite3

from ouro.core.compaction import CompactionRecord, CompactionReference
from ouro.core.errors import PersistenceError
from ouro.core.persistence import decode_versioned_record_json


def read_references(connection: sqlite3.Connection, session_id: str) -> list[CompactionReference]:
    return [
        CompactionReference(
            compaction_id=identity,
            previous_compaction_id=previous,
            covered_end_message_id=covered,
            history_boundary_message_id=boundary,
        )
        for identity, previous, covered, boundary in connection.execute(
            "SELECT compaction_id, previous_compaction_id, covered_end_message_id, "
            "history_boundary_message_id FROM compactions WHERE session_id = ? ORDER BY row_id",
            (session_id,),
        )
    ]


def insert_compaction(
    connection: sqlite3.Connection, record: CompactionRecord, *, revision: int = 0
) -> None:
    connection.execute(
        "INSERT INTO compactions(session_id, compaction_id, previous_compaction_id, "
        "covered_end_message_id, history_boundary_message_id, payload, modified_revision) "
        "VALUES(?, ?, ?, ?, ?, ?, ?)",
        (
            record.session_id,
            record.compaction_id,
            record.previous_compaction_id,
            record.covered_end_message_id,
            record.history_boundary_message_id,
            record.model_dump_json(),
            revision,
        ),
    )


def update_compaction_boundary(connection: sqlite3.Connection, record: CompactionRecord) -> None:
    connection.execute(
        "UPDATE compactions SET history_boundary_message_id = ?, payload = ? "
        "WHERE session_id = ? AND compaction_id = ?",
        (
            record.history_boundary_message_id,
            record.model_dump_json(),
            record.session_id,
            record.compaction_id,
        ),
    )


def decode_compaction(payload: str | bytes, session_id: str, identity: str) -> CompactionRecord:
    record = decode_versioned_record_json(CompactionRecord, payload, label="compaction")
    if record.compaction_id != identity or record.session_id != session_id:
        raise PersistenceError("compaction record has a foreign identity")
    return record


def find_compaction(
    connection: sqlite3.Connection, session_id: str, identity: str
) -> CompactionRecord | None:
    row = connection.execute(
        "SELECT payload FROM compactions WHERE session_id = ? AND compaction_id = ?",
        (session_id, identity),
    ).fetchone()
    return decode_compaction(row[0], session_id, identity) if row is not None else None


def read_compaction(
    connection: sqlite3.Connection, session_id: str, identity: str
) -> CompactionRecord:
    record = find_compaction(connection, session_id, identity)
    if record is None:
        raise PersistenceError(f"session {session_id} references missing compaction {identity}")
    return record


def read_compactions(connection: sqlite3.Connection, session_id: str) -> list[CompactionRecord]:
    return [
        decode_compaction(payload, session_id, identity)
        for identity, payload in connection.execute(
            "SELECT compaction_id, payload FROM compactions WHERE session_id = ? ORDER BY row_id",
            (session_id,),
        )
    ]
