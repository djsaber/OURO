import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from ouro.adapters.sqlite import SQLiteStore, database
from ouro.kernel.session import SessionListQuery, SessionMeta, SessionUiMeta


def test_schema_executes_complete_trigger_and_quoted_semicolons(tmp_path, monkeypatch):
    schema = tmp_path / "schema.sql"
    schema.write_text(
        database._SCHEMA_PATH.read_text("utf-8")
        + """
        CREATE TABLE notes (body TEXT); CREATE TABLE audit (entry TEXT);
        CREATE TRIGGER note_added AFTER INSERT ON notes BEGIN
            INSERT INTO audit VALUES ('added; ' || NEW.body);
            INSERT INTO audit VALUES ('done');
        END;
        """,
        encoding="utf-8",
    )
    monkeypatch.setattr(database, "_SCHEMA_PATH", schema)
    with SQLiteStore(tmp_path) as store, store._db.transaction(write=True) as conn:
        conn.execute("INSERT INTO notes VALUES ('note')")
        assert [r[0] for r in conn.execute("SELECT entry FROM audit ORDER BY rowid")] == [
            "added; note",
            "done",
        ]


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


def test_reads_and_writes_reuse_the_store_connection_and_close_it(tmp_path, monkeypatch):
    opened = []
    connect = sqlite3.connect

    def capture(*args, **kwargs):
        connection = connect(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", capture)
    with SQLiteStore(tmp_path) as store:
        for i in range(3):
            sid = store.ledger.create_session(SessionMeta(), SessionUiMeta(str(i))).meta.session_id
            assert store.query.get_session(sid).ui.title == str(i)
        [handle] = opened
        assert handle.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert handle.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        handle.execute("SELECT 1")
    assert not (tmp_path / "ouro.db-wal").exists()


def test_failed_transaction_is_invisible_to_existing_readers_and_releases_writer(tmp_path):
    with SQLiteStore(tmp_path) as writer, SQLiteStore(tmp_path) as reader:
        sid = writer.ledger.create_session(SessionMeta(), SessionUiMeta("original")).meta.session_id
        with pytest.raises(ValueError, match="cancel"):
            with writer._db.transaction(write=True) as conn:
                conn.execute("UPDATE sessions SET title='uncommitted' WHERE session_id=?", (sid,))
                row = conn.execute(
                    "SELECT title FROM sessions WHERE session_id=?", (sid,)
                ).fetchone()
                assert row[0] == "uncommitted"
                assert reader.query.get_session(sid).ui.title == "original"
                raise ValueError("cancel")
        assert writer.query.get_session(sid).ui.title == "original"
        reader.ledger.update_metadata(sid, ui={"title": "published"})
        assert writer.query.get_session(sid).ui.title == "published"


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
