"""Canonical Session heads shared by the native stores."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable

from pydantic import ValidationError

from ouro.core.errors import PersistenceError
from ouro.core.persistence import decode_versioned_record_json
from ouro.core.session_queries import SessionRemovalEntry
from ouro.core.state import SessionRecord


def require_session(connection: sqlite3.Connection, session_id: str) -> None:
    if (
        connection.execute("SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        is None
    ):
        raise FileNotFoundError(session_id)


def read_session(connection: sqlite3.Connection, session_id: str) -> SessionRecord:
    row = connection.execute(
        "SELECT payload FROM sessions WHERE session_id = ?", (session_id,)
    ).fetchone()
    if row is None:
        raise FileNotFoundError(session_id)
    return decode_session(session_id, row[0])


def decode_session(session_id: str, payload: str | bytes) -> SessionRecord:
    session = decode_versioned_record_json(SessionRecord, payload, label="Session")
    if session.session_id != session_id:
        raise PersistenceError("Session record has a foreign identity")
    return session


def write_session(connection: sqlite3.Connection, session: SessionRecord) -> None:
    connection.execute(
        "INSERT INTO sessions VALUES (?, ?) ON CONFLICT(session_id) "
        "DO UPDATE SET payload = excluded.payload",
        (session.session_id, session.model_dump_json()),
    )


def session_fields(payload: str | bytes | None) -> dict[str, object]:
    try:
        raw = json.loads(payload) if payload is not None else None
    except ValueError, RecursionError:
        return {}
    return raw if isinstance(raw, dict) else {}


def decode_removal_entry(
    identity: str,
    payload: bytes | None,
    fallback: Callable[[str], SessionRemovalEntry | None] | None = None,
) -> SessionRemovalEntry | None:
    if payload is not None:
        try:
            entry = SessionRemovalEntry.model_validate_json(payload)
        except ValidationError:
            pass
        else:
            if entry.session_id != identity:
                return fallback(identity) if fallback else None
            if entry.session_kind == "primary" or (
                entry.session_kind == "subagent"
                and entry.parent_session_id
                and entry.root_session_id
            ):
                return entry

    prior = fallback(identity) if fallback else None
    raw = session_fields(payload)
    if not raw or raw.get("session_id", identity) != identity:
        return prior
    fields = {
        key: raw[key] for key in SessionRemovalEntry.model_fields if isinstance(raw.get(key), str)
    }
    if fields.get("session_kind") not in ("primary", "subagent"):
        fields.pop("session_kind", None)
    return (prior or SessionRemovalEntry(session_id=identity)).model_copy(update=fields)
