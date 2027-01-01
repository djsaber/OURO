import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from time import monotonic, sleep

from ouro.kernel.errors import ConflictError, MissingRecordError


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


_SCHEMA_VERSION = 15
_SCHEMA_PATH = Path(__file__).with_name("schema.sql")


class Database:
    """A store owns one connection. Separate stores share SQLite's WAL and writer lock."""

    def __init__(self, home: Path) -> None:
        home.mkdir(parents=True, exist_ok=True)
        self.home = home
        self._lock = RLock()
        # Explicit SQL transactions keep executescript inside the first opener's write lock.
        self._conn = sqlite3.connect(home / "ouro.db", autocommit=True, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.create_function("casefold", 1, str.casefold, deterministic=True)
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
                    conn.executescript(_SCHEMA_PATH.read_text("utf-8"))
                    conn.execute("PRAGMA application_id=1330991695")
                    conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        application = conn.execute("PRAGMA application_id").fetchone()[0]
        if version == 14 and application == 1330991695:
            with self.transaction(write=True):
                if conn.execute("PRAGMA user_version").fetchone()[0] == 14:
                    schema = _SCHEMA_PATH.read_text("utf-8")
                    start = schema.index("CREATE TABLE session_tool_grants ")
                    conn.execute(schema[start : schema.index(";", start)])
                    conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
                version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version != _SCHEMA_VERSION or application != 1330991695:
            if application == 1330991695:
                raise ValueError(
                    f"unrecognized ouro.db format (schema version {version}, "
                    f"expected {_SCHEMA_VERSION}; use a new --home or move the existing "
                    "ouro.db aside)"
                )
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

    @contextmanager
    def transaction(
        self, *, write: bool = False, durable: bool = False
    ) -> Iterator[sqlite3.Connection]:
        with self._lock:
            cursor = self._conn.cursor()
            if durable:
                cursor.execute("PRAGMA synchronous=FULL")
            try:
                cursor.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield self._conn
                cursor.execute("COMMIT")
            except BaseException as exc:
                if self._conn.in_transaction:
                    cursor.execute("ROLLBACK")
                if isinstance(exc, sqlite3.IntegrityError):
                    raise ConflictError(str(exc)) from exc
                raise
            finally:
                if durable:
                    cursor.execute("PRAGMA synchronous=NORMAL")

    def close(self) -> None:
        with self._lock:
            self._conn.close()
