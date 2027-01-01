import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from ouro.adapters.sqlite import SQLiteStore, database
from ouro.kernel.session import SessionListQuery, SessionMeta, SessionUiMeta


def test_failed_schema_rolls_back_and_next_open_can_initialize(tmp_path, monkeypatch):
    schema = tmp_path / "broken.sql"
    schema.write_text(
        "CREATE TABLE partial (id INTEGER); CREATE TABLE partial (id INTEGER);",
        encoding="utf-8",
    )
    with monkeypatch.context() as patch:
        patch.setattr(database, "_SCHEMA_PATH", schema)
        with pytest.raises(sqlite3.OperationalError, match="already exists"):
            SQLiteStore(tmp_path)
    with closing(sqlite3.connect(tmp_path / "ouro.db")) as conn:
        assert not conn.execute("SELECT name FROM sqlite_master").fetchall()
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert conn.execute("PRAGMA application_id").fetchone()[0] == 0
    with SQLiteStore(tmp_path) as store:
        assert store.query.list_sessions(SessionListQuery()) == []


def test_closing_store_releases_database_files(tmp_path):
    with SQLiteStore(tmp_path) as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta("saved")).meta.session_id
        assert store.query.get_session(sid).ui.title == "saved"

    assert not (tmp_path / "ouro.db-wal").exists()
    with SQLiteStore(tmp_path) as reopened:
        assert reopened.query.get_session(sid).ui.title == "saved"


def test_concurrent_first_open_and_threaded_borrows_keep_all_commits(tmp_path):
    barrier = Barrier(3)

    def create(i):
        barrier.wait()
        with SQLiteStore(tmp_path) as store:
            store.ledger.create_session(SessionMeta(str(i)), SessionUiMeta(str(i)))

    with ThreadPoolExecutor(max_workers=3) as threads:
        list(threads.map(create, range(3)))
        with SQLiteStore(tmp_path) as store:
            snapshots = list(threads.map(store.query.get_session, ["0", "1", "2"]))
            assert [s.ui.title for s in snapshots] == ["0", "1", "2"]
            assert {r.session_id for r in store.query.list_sessions(SessionListQuery())} == {
                "0",
                "1",
                "2",
            }


def test_upgrading_v14_preserves_sessions_without_granting_consent(tmp_path, monkeypatch):
    with SQLiteStore(tmp_path) as store:
        original = store.ledger.create_session(SessionMeta(), SessionUiMeta("saved"))
    with closing(sqlite3.connect(tmp_path / "ouro.db")) as db, db:
        db.execute("DROP TABLE session_tool_grants")
        db.execute("PRAGMA user_version=14")

    # Fail after the table was created but before the new version is recorded.
    connect = sqlite3.connect

    def deny_version_write(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_authorizer(
            lambda op, name, value, *_: (
                sqlite3.SQLITE_DENY
                if op == sqlite3.SQLITE_PRAGMA and name == "user_version" and value is not None
                else sqlite3.SQLITE_OK
            )
        )
        return db

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", deny_version_write)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            SQLiteStore(tmp_path)
    with closing(connect(tmp_path / "ouro.db")) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 14
        assert not db.execute("PRAGMA table_info(session_tool_grants)").fetchall()
    with SQLiteStore(tmp_path) as reopened:
        assert reopened.query.get_session(original.meta.session_id) == original
