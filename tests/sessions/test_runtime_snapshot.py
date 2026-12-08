from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from ouro.core.compaction import CompactionRecord
from ouro.core.errors import PersistenceError
from ouro.core.messages import MessageRecord
from ouro.core.state import RunRecord, SessionRecord
from ouro.sessions.backends.files.store import LocalSessionStore
from ouro.sessions.backends.sqlite.store import SQLiteSessionStore
from tests.session_storage import session_connection
from tests.session_summaries import commit_summary


@pytest.fixture(params=[LocalSessionStore, SQLiteSessionStore])
def store(tmp_path, request):
    result = request.param(
        tmp_path / "sessions.db" if request.param is SQLiteSessionStore else tmp_path / "files"
    )
    result.initialize()
    return result


@pytest.mark.parametrize("damage", ["run_id", "session_id", "encoding"])
def test_catalog_and_history_isolate_a_damaged_run(store, damage):
    session = SessionRecord(last_run_id="run_local", active_run_id="run_local")
    store.create_session(session)
    run = RunRecord(session_id=session.session_id, run_id="run_local", status="running")
    store.save_run(run)
    other = SessionRecord(last_run_id="run_other")
    store.create_session(other)
    store.save_run(RunRecord(session_id=other.session_id, run_id="run_other", status="running"))
    if damage == "encoding":
        payload = b"\xff"
    else:
        foreign = "run_other" if damage == "run_id" else other.session_id
        payload = run.model_copy(update={damage: foreign}).model_dump_json().encode()
    with session_connection(store, session.session_id) as connection:
        connection.execute(
            "UPDATE runs SET payload = CAST(? AS TEXT) WHERE session_id = ? AND run_id = ?",
            (payload, session.session_id, run.run_id),
        )
    store.refresh_catalog(session.session_id)
    refreshed = {entry.session_id: entry for entry in store.read_catalog().sessions}
    entries = {entry.session_id: entry for entry in store.rebuild_catalog().sessions}
    for damaged in (refreshed[session.session_id], entries[session.session_id]):
        assert damaged.health == "corrupt" and damaged.error_detail
        assert damaged.status != "active" and damaged.active_run_id is None
    assert entries[other.session_id].health == "ok"
    assert entries[other.session_id].active_run_id == "run_other"
    for read in (store.load_runs, store.load_session_observation, store.load_session):
        with pytest.raises(PersistenceError):
            read(session.session_id)
    with pytest.raises(PersistenceError):
        store.load_observation_changes(
            session.session_id,
            after_revision=0,
            through_revision=store.observation_revision(session.session_id),
            limit=10,
        )


@pytest.mark.parametrize("history_size", [4, 2048])
def test_runtime_snapshot_does_not_read_message_or_summary_storage(
    store, monkeypatch, history_size
):
    session = SessionRecord()
    run = RunRecord(session_id=session.session_id, status="completed")
    session.last_run_id = run.run_id
    messages = [
        MessageRecord.text(
            session_id=session.session_id,
            run_id=run.run_id,
            role="user",
            text=f"{index}:" + "x" * 128,
        )
        for index in range(history_size)
    ]
    store.create_session_snapshot(session, messages)
    store.save_run(run)
    summary = CompactionRecord(
        session_id=session.session_id,
        strategy_id="test",
        trigger="manual",
        summary="covered history",
        covered_message_count=history_size - 1,
        covered_end_message_id=messages[-2].message_id,
        history_boundary_message_id=messages[-1].message_id,
    )
    commit_summary(store, summary)

    if isinstance(store, LocalSessionStore):
        original = Path.open

        def guarded(path, *args, **kwargs):
            if path.name == "messages.jsonl":
                pytest.fail(f"execution metadata read history: {path}")
            return original(path, *args, **kwargs)

        connect = sqlite3.connect

        def authorize(action, table, column, database, source):
            if action == sqlite3.SQLITE_READ and table in {"locations", "compactions"}:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def guarded_connection(*args, **kwargs):
            connection = connect(*args, **kwargs)
            connection.set_authorizer(authorize)
            return connection

        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", guarded)
            patch.setattr(sqlite3, "connect", guarded_connection)
            snapshot = store.load_runtime_session(session.session_id)
    else:
        denied = []

        def authorize(action, table, column, database, source):
            if action == sqlite3.SQLITE_READ and table in {"messages", "compactions"}:
                denied.append((table, column))
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        with store.session_read(session.session_id) as connection:
            connection.set_authorizer(authorize)
            try:
                snapshot = store.load_runtime_session(session.session_id)
            finally:
                connection.set_authorizer(None)
        assert denied == []

    assert snapshot.session.message_count == history_size
    assert snapshot.session.context_selection.compaction_id == summary.compaction_id
    assert snapshot.runs == [run]
    full = store.load_session(session.session_id)
    observed = store.load_session_observation(session.session_id)
    assert len(full.messages) == len(observed.messages) == history_size
    assert full.active_compaction == observed.active_compaction == summary


def test_run_membership_uses_metadata_and_tracks_withdrawal(store, monkeypatch):
    session = SessionRecord()
    first = MessageRecord.text(session_id=session.session_id, run_id="run_a", role="user", text="a")
    last = MessageRecord.text(
        session_id=session.session_id, run_id="run_b", role="assistant", text="b"
    )
    store.create_session(session)
    store.append_messages([first, last])

    def forbid_body(*args, **kwargs):
        pytest.fail("membership must not materialize message bodies")

    with monkeypatch.context() as patch:
        if isinstance(store, LocalSessionStore):
            patch.setattr(store._messages, "fact", forbid_body)
        else:
            patch.setattr(store, "_materialize_message", forbid_body)
        assert store.has_run_messages(session.session_id, "run_a")
        assert store.has_run_messages(session.session_id, "run_b")
        assert not store.has_run_messages(session.session_id, "run_missing")
        assert store.has_input_messages(session.session_id)
    store.truncate_messages(
        session.session_id,
        before_message_id=last.message_id,
        expected_last_message_id=last.message_id,
    )
    assert store.has_run_messages(session.session_id, "run_a")
    assert not store.has_run_messages(session.session_id, "run_b")
    store.truncate_messages(
        session.session_id,
        before_message_id=first.message_id,
        expected_last_message_id=first.message_id,
    )
    assert not store.has_input_messages(session.session_id)
