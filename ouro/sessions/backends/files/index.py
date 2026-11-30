from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Generator, Mapping
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from ouro.core.base import utc_now
from ouro.core.errors import PersistenceError, UnsupportedDataVersionError
from ouro.core.inputs import resolve_input_content
from ouro.core.messages import MessageRecord
from ouro.core.session_queries import SessionHealth, SessionIndexEntry
from ouro.local_io import write_model_atomic
from ouro.local_locks import FileMutationLock
from ouro.sessions.backends.files.database import connect_data
from ouro.sessions.backends.files.messages import FileMessageRecords
from ouro.sessions.catalog import (
    SessionCatalogProjection,
    catalog_entry_from_projection,
    catalog_entry_from_session,
    sort_catalog_entries,
)
from ouro.sessions.index import (
    SessionIndex,
    invalid_session_index_entry,
    retain_unreadable_session_links,
)
from ouro.sessions.sqlite_connections import ExecutionConnections
from ouro.sessions.sqlite_inputs import read_preview_input
from ouro.sessions.sqlite_runs import read_run
from ouro.sessions.sqlite_sessions import decode_session, session_fields

_RECORD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
_MAX_PREVIEW_SCAN_BYTES = 64 * 1024


class LocalSessionIndex:
    """Disposable local catalog built only from canonical session artifacts."""

    def __init__(
        self,
        sessions_dir: Path,
        locks_dir: Path,
        connections: Mapping[str, ExecutionConnections],
    ) -> None:
        self.sessions_dir = sessions_dir
        self.index_path = sessions_dir / "index.json"
        self.lock_path = locks_dir / "catalog.lock"
        self._connections = connections

    def try_initialize(self) -> str | None:
        """Create the initial empty projection without reading Session history."""

        try:
            if self.index_path.exists():
                return None
            has_sessions = any(
                path.is_dir() and not path.name.startswith(".")
                for path in self.sessions_dir.iterdir()
            )
            if has_sessions:
                return f"session index is missing and requires rebuild: {self.index_path}"
            write_model_atomic(self.index_path, SessionIndex())
        except (OSError, PersistenceError, ValueError) as exc:
            return str(exc)
        return None

    def scan(self) -> SessionIndex:
        entries = [
            self._build_entry(session_dir)
            for session_dir in sorted(self.sessions_dir.iterdir())
            if session_dir.is_dir() and not session_dir.name.startswith(".")
        ]
        retain_unreadable_session_links(entries, lambda: self.load().sessions)
        return SessionIndex(sessions=sort_catalog_entries(entries))

    def rebuild(self) -> SessionIndex:
        lock = FileMutationLock(self.lock_path)
        if not lock.acquire(timeout=0):
            raise PersistenceError("session index is busy")
        try:
            return self._write(self.scan())
        finally:
            lock.release()

    def try_update(self, *session_ids: str) -> str | None:
        """Replace the selected entries in one catalog publication."""

        selected = set(session_ids)
        for identity in selected:
            if not _RECORD_ID.fullmatch(identity):
                return f"invalid session id: {identity!r}"
        lock = FileMutationLock(self.lock_path)
        try:
            if not lock.acquire(timeout=0):
                return "session index is busy"
            index = self.load()
            entries = [entry for entry in index.sessions if entry.session_id not in selected]
            changed = []
            for identity in selected:
                session_dir = self.sessions_dir / identity
                if session_dir.is_dir():
                    changed.append(self._build_entry(session_dir))
            entries.extend(retain_unreadable_session_links(changed, lambda: index.sessions))
            self._write(SessionIndex(sessions=sort_catalog_entries(entries)))
        except (OSError, PersistenceError, ValueError) as exc:
            return str(exc)
        finally:
            lock.release()
        return None

    @contextmanager
    def removing(self, session_ids: tuple[str, ...]) -> Generator[str | None]:
        """Remove staged members and restore their projection if publication rolls back."""
        with ExitStack() as locks:
            try:
                locks.enter_context(FileMutationLock(self.lock_path))
                try:
                    previous = self.load()
                except PersistenceError:
                    previous = None
                if previous is None:
                    remaining = self.scan()
                else:
                    removed = set(session_ids)
                    remaining = SessionIndex(
                        sessions=[
                            entry for entry in previous.sessions if entry.session_id not in removed
                        ]
                    )
                self._write(remaining)
            except (OSError, PersistenceError, ValueError) as exc:
                yield str(exc)
            else:
                try:
                    yield None
                except OSError, PersistenceError:
                    self._write(previous if previous is not None else self.scan())
                    raise

    def load(self, source_ids: frozenset[str] | None = None) -> SessionIndex:
        try:
            payload = json.loads(self.index_path.read_text("utf-8"))
            raw_sessions = payload.get("sessions") if isinstance(payload, dict) else None
            if not isinstance(payload, dict) or not isinstance(raw_sessions, list):
                raise ValueError("session index must contain a sessions list")
            header = SessionIndex.model_validate({**payload, "sessions": []})
            entries: list[SessionIndexEntry] = []
            for index, raw_entry in enumerate(raw_sessions):
                if source_ids is not None:
                    source = (
                        raw_entry.get("context_source_session_id")
                        if isinstance(raw_entry, dict)
                        else None
                    )
                    if not isinstance(source, str) or source not in source_ids:
                        continue
                try:
                    entry = SessionIndexEntry.model_validate(raw_entry)
                except ValidationError as exc:
                    entry = invalid_session_index_entry(
                        raw_entry,
                        error=str(exc),
                        fallback_session_id=f"invalid_catalog_entry_{index}",
                        error_scope="catalog",
                    )
                entries.append(entry)
            return header.model_copy(
                update={
                    "sessions": sort_catalog_entries(entries) if source_ids is None else entries
                }
            )
        except (OSError, ValidationError, ValueError) as exc:
            raise PersistenceError(
                f"could not load session index {self.index_path}; rebuild required: {exc}"
            ) from exc

    def _build_entry(self, session_dir: Path) -> SessionIndexEntry:
        session_id = session_dir.name
        if not _RECORD_ID.fullmatch(session_id):
            return self._corrupt_entry(session_dir)
        try:
            with connect_data(
                session_dir, connections=self._connections.get(session_id)
            ) as connection:
                return self._read_entry(connection, session_dir)
        except (OSError, PersistenceError) as exc:
            return self._corrupt_entry(session_dir, error_detail=str(exc))

    def _read_entry(self, connection: sqlite3.Connection, session_dir: Path) -> SessionIndexEntry:
        session_id = session_dir.name
        row = connection.execute(
            "SELECT payload FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            raise FileNotFoundError(session_id)
        raw_session = row[0]
        try:
            session = decode_session(session_id, raw_session)
        except UnsupportedDataVersionError as exc:
            return invalid_session_index_entry(
                session_fields(raw_session),
                fallback_session_id=session_id,
                health="unsupported_version",
                error=str(exc),
            )
        except (PersistenceError, ValidationError, ValueError) as exc:
            return invalid_session_index_entry(
                session_fields(raw_session),
                fallback_session_id=session_id,
                error=str(exc),
            )

        try:
            projection = SessionCatalogProjection(
                latest_run=read_run(connection, session_id, session.last_run_id)
                if session.last_run_id is not None
                else None,
                latest_message=self._latest_message(connection, session_dir / "messages.jsonl"),
                message_count=session.message_count,
                run_count=session.run_count,
                resource_count=session.resource_count,
            )
        except UnsupportedDataVersionError as exc:
            return catalog_entry_from_session(
                session,
                health="unsupported_version",
                error_detail=str(exc),
            )
        except (FileNotFoundError, PersistenceError) as exc:
            return catalog_entry_from_session(
                session,
                health="corrupt",
                error_detail=str(exc),
            )
        return catalog_entry_from_projection(session, projection)

    @staticmethod
    def _latest_message(connection: sqlite3.Connection, path: Path) -> MessageRecord | None:
        session_id = path.parent.name
        remaining = _MAX_PREVIEW_SCAN_BYTES
        if not path.exists():
            return None
        with path.open("rb") as journal:
            end = journal.seek(0, 2)
            for (offset,) in connection.execute(
                "SELECT offset FROM locations ORDER BY position DESC"
            ):
                size = end - offset - 1  # Native records end with one LF.
                if size > remaining:
                    break
                if size < 0:
                    raise PersistenceError("message offset is outside the journal")
                journal.seek(offset)
                fact = FileMessageRecords.entry(journal.read(size), session_id=session_id)
                end = offset
                remaining -= size
                if fact.role not in {"user", "assistant"}:
                    continue
                if fact.input_id is not None:
                    selected = read_preview_input(
                        connection,
                        session_id,
                        fact.input_id,
                        byte_limit=remaining,
                    )
                    if selected is None:
                        break
                    record, size = selected
                    remaining -= size
                    fact = fact.model_copy(update=resolve_input_content(fact, record))
                    fact.validate_tool_fields()
                if fact.text_content:
                    return fact
        return None

    def _corrupt_entry(
        self,
        session_dir: Path,
        *,
        health: SessionHealth = "corrupt",
        error_detail: str | None = None,
    ) -> SessionIndexEntry:
        try:
            modified = datetime.fromtimestamp(session_dir.stat().st_mtime, UTC)
        except OSError:
            modified = utc_now()
        return SessionIndexEntry(
            session_id=session_dir.name,
            session_kind=None,
            root_session_id=session_dir.name,
            title=(
                "Unsupported data version" if health == "unsupported_version" else "Corrupt session"
            ),
            created_at=modified,
            updated_at=modified,
            last_activity_at=modified,
            status="failed",
            health=health,
            error_detail=error_detail,
        )

    def _write(self, index: SessionIndex) -> SessionIndex:
        write_model_atomic(self.index_path, index)
        return index
