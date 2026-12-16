import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from time import monotonic, sleep

from ouro.kernel.errors import ConflictError, MissingRecordError

from .tool_protocol import migrate_v7


def stamp(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("an aware datetime is required")
    return value.astimezone(UTC).isoformat()


def encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def required(row: sqlite3.Row | None, identity: str) -> sqlite3.Row:
    if row is None:
        raise MissingRecordError(identity)
    return row


_SCHEMA_VERSION = 8


class Database:
    """A store owns one connection. Separate stores share SQLite's WAL and writer lock."""

    def __init__(self, home: Path) -> None:
        home.mkdir(parents=True, exist_ok=True)
        self.home = home
        self._lock = RLock()
        self._conn = sqlite3.connect(
            home / "ouro.db", isolation_level=None, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        try:
            self._initialize()
        except BaseException:
            self.close()
            raise

    def _initialize(self) -> None:
        conn = self._conn
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        if conn.execute("PRAGMA user_version").fetchone()[0] == 0:
            with self.transaction(write=True):
                if not conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                    for statement in (
                        Path(__file__).with_name("schema.sql").read_text("utf-8").split(";")
                    ):
                        if statement.strip():
                            conn.execute(statement)
                    conn.execute("PRAGMA application_id=1330991695")
                    conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
        if (
            conn.execute("PRAGMA user_version").fetchone()[0] == 7
            and conn.execute("PRAGMA application_id").fetchone()[0] == 1330991695
        ):
            with self.transaction(write=True):
                if conn.execute("PRAGMA user_version").fetchone()[0] == 7:
                    migrate_v7(conn)
                    conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
        if (
            conn.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA_VERSION
            or conn.execute("PRAGMA application_id").fetchone()[0] != 1330991695
        ):
            raise ValueError("unrecognized ouro.db format")
        if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            # SQLite can return BUSY immediately when two first openers change journal mode.
            deadline = monotonic() + 5
            while True:
                try:
                    conn.execute("PRAGMA journal_mode=WAL").fetchone()
                    break
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or monotonic() >= deadline:
                        raise
                    sleep(0.01)
        conn.execute("PRAGMA synchronous=NORMAL")
        # Within a session SQLite orders equal index keys by rowid. Older
        # stores put the wall clock in between, forcing a sort for every run.
        if len(conn.execute("PRAGMA index_info(runs_session)").fetchall()) > 1:
            with self.transaction(write=True):
                conn.execute("DROP INDEX runs_session")
                conn.execute("CREATE INDEX runs_session ON runs(session_id)")
        # Also install these access paths on existing v7 stores.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS usage_session_request "
            "ON usage_entries(session_id,request_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS delegations_parent_run ON delegations(parent_run_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS sessions_parent ON sessions(parent_session_id) "
            "WHERE parent_session_id IS NOT NULL"
        )

    @contextmanager
    def transaction(
        self, *, write: bool = False, durable: bool = False
    ) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if durable:
                self._conn.execute("PRAGMA synchronous=FULL")
            try:
                self._conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield self._conn
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                self._conn.rollback()
                raise ConflictError(str(exc)) from exc
            except BaseException:
                self._conn.rollback()
                raise
            finally:
                if durable:
                    self._conn.execute("PRAGMA synchronous=NORMAL")

    def close(self) -> None:
        with self._lock:
            self._conn.close()
