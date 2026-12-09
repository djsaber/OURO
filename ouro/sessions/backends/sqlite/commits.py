from __future__ import annotations

import sqlite3
from functools import partial

from ouro.core.errors import PersistenceError
from ouro.core.harness import HarnessVersion
from ouro.core.message_frames import MessageTruncation
from ouro.core.messages import MessageFact
from ouro.core.persistence import decode_versioned_record_json
from ouro.core.session_commits import (
    HistoryBoundaryUnavailable,
    SessionCommit,
    SessionCommitResult,
)
from ouro.core.state import SessionRecord
from ouro.sessions.backends.commits import (
    HistoryCut,
    prepare_native_commit,
    read_commit_head,
    write_commit_records,
)
from ouro.sessions.backends.sqlite.messages import (
    find_message_fact,
    truncate_messages,
    write_messages,
)
from ouro.sessions.sqlite_sessions import read_session


class SQLiteSessionCommits:
    """Native Session commits on the adapter's existing transaction connection."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def load_session_harness(self, session_id: str) -> tuple[SessionRecord, HarnessVersion]:
        session = read_session(self.connection, session_id)
        version = self.load_harness(session_id, session.harness_version)
        return session, version

    def load_harness(self, session_id: str, version_id: str) -> HarnessVersion:
        row = self.connection.execute(
            "SELECT payload FROM harness_versions WHERE session_id = ? AND version_id = ?",
            (session_id, version_id),
        ).fetchone()
        if row is None:
            raise PersistenceError(f"Harness checkpoint not found: {version_id}")
        return decode_harness(session_id, version_id, row[0])

    def save_version(self, version: HarnessVersion) -> None:
        row = self.connection.execute(
            "SELECT payload FROM harness_versions WHERE session_id = ? AND version_id = ?",
            (version.session_id, version.version_id),
        ).fetchone()
        if row is not None:
            if decode_harness(version.session_id, version.version_id, row[0]) != version:
                raise PersistenceError("immutable Harness checkpoint cannot be overwritten")
            return
        self.connection.execute(
            "INSERT INTO harness_versions(session_id, version_id, payload) VALUES(?, ?, ?)",
            (version.session_id, version.version_id, version.model_dump_json()),
        )

    def commit(self, request: SessionCommit) -> SessionCommitResult:
        session_id = request.before.session_id
        connection = self.connection
        current = read_commit_head(connection, request)
        cut = None
        cut_row = None
        if request.before_message_id is not None:
            cut, cut_row = _locate_cut(connection, session_id, request.before_message_id)
        decision, message_resources = prepare_native_commit(
            connection,
            request,
            current,
            load_harness=self.load_harness,
            find_message=partial(find_message_fact, connection, session_id),
            cut=cut,
        )
        result = decision.result
        if decision.clear_response_draft:
            connection.execute("DELETE FROM response_streams WHERE session_id = ?", (session_id,))
        for version in decision.versions:
            self.save_version(version)
        if cut_row is not None:
            truncate_messages(connection, session_id, cut_row)
        write_messages(connection, result.messages, resource_refs=message_resources)
        write_commit_records(connection, decision)
        if request.request_manifest is not None:
            manifest = request.request_manifest
            connection.execute(
                "INSERT INTO latest_contexts(session_id, context_id, payload) VALUES(?, ?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET "
                "context_id = excluded.context_id, payload = excluded.payload",
                (session_id, manifest.context_id, manifest.model_dump_json()),
            )
        return result


def _locate_cut(
    connection: sqlite3.Connection, session_id: str, message_id: str
) -> tuple[HistoryCut, int]:
    row = connection.execute(
        "SELECT row_id, payload FROM messages WHERE session_id = ? AND message_id = ?",
        (session_id, message_id),
    ).fetchone()
    if row is None:
        raise HistoryBoundaryUnavailable("message boundary not found")
    cut_row = row[0]
    withdrawn_inputs = tuple(
        row[0]
        for row in connection.execute(
            "SELECT DISTINCT json_extract(payload, '$.input_ref.input_id') "
            "FROM messages WHERE session_id = ? AND row_id >= ? "
            "AND json_type(payload, '$.input_ref.input_id') = 'text'",
            (session_id, cut_row),
        )
    )
    first = decode_versioned_record_json(MessageFact, row[1], label="history boundary")
    previous_row = connection.execute(
        "SELECT payload FROM messages WHERE session_id = ? AND row_id < ? "
        "ORDER BY row_id DESC LIMIT 1",
        (session_id, cut_row),
    ).fetchone()
    retained = (
        None
        if previous_row is None
        else decode_versioned_record_json(
            MessageFact, previous_row[0], label="retained history head"
        )
    )
    removed = {
        row[0]
        for row in connection.execute(
            "SELECT message_id FROM messages WHERE session_id = ? AND row_id >= ?",
            (session_id, cut_row),
        )
    }
    truncation = MessageTruncation(
        first_removed=first, last_retained=retained, removed_count=len(removed)
    )
    return HistoryCut(truncation, removed, withdrawn_inputs), cut_row


def decode_harness(session_id: str, version_id: str, payload: str) -> HarnessVersion:
    version = decode_versioned_record_json(HarnessVersion, payload, label="Harness checkpoint")
    if version.session_id != session_id or version.version_id != version_id:
        raise PersistenceError("Harness checkpoint has a foreign identity")
    return version
