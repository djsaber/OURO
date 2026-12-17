import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from io import BytesIO
from threading import Barrier

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.errors import ConflictError
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunRecord
from ouro.kernel.session import SessionMeta, SessionUiMeta
from ouro.kernel.tool import ToolCallRecord, ToolOutcomeRecord


@pytest.mark.parametrize("prepared", [False, True])
def test_failed_commit_preserves_resource_bytes(store, sid, prepared):
    owner = "draft" if prepared else sid
    ref = store.resources.put(
        owner, BytesIO(b"original"), name="note", media_type="text/plain", prepared=prepared
    )
    table = "prepared_resources" if prepared else "session_resources"
    # A deferred FK violation fails at COMMIT, after the delete statement has succeeded.
    store._db._conn.execute(
        f"CREATE TEMP TRIGGER reject AFTER DELETE ON {table} "
        "BEGIN UPDATE sessions SET last_message_id='missing'; END"
    )
    with pytest.raises(ConflictError):
        if prepared:
            store.resources.release_prepared(owner, ())
        else:
            store.remove_resource(owner, ref.resource_id)
    with store.resources.open(owner, ref.resource_id, prepared=prepared) as file:
        assert file.read() == b"original"


@pytest.mark.parametrize("phase", ["trash", "replace", "committed"])
def test_reopen_after_interrupted_resource_move(tmp_path, phase):
    with SQLiteStore(tmp_path) as store:
        store.ledger.create_session(SessionMeta("s"), SessionUiMeta("incoming"))
        ref = store.resources.put("s", BytesIO(b"new"), name="note", media_type="text/plain")
        with store.query.export_session_bundle("s") as bundle:
            (tmp_path / "bundle.zip").write_bytes(bundle.read())
        store.ledger.update_metadata("s", ui={"title": "local"})
        (tmp_path / "resources" / "s" / ref.resource_id / ref.name).write_bytes(b"old")
    worker = """
import os, sys
from pathlib import Path
from ouro.adapters.sqlite import SQLiteStore, archive

home, phase = Path(sys.argv[1]), sys.argv[2]
store = SQLiteStore(home)
if phase == "committed":
    archive.discard_backup = lambda *args: os._exit(17)
else:
    def before_commit(sql):
        if sql == "COMMIT":
            os._exit(17)
    store._db._conn.set_trace_callback(before_commit)
if phase == "trash":
    store.ledger.trash_tree("s", ("s",))
else:
    with (home / "bundle.zip").open("rb") as bundle:
        store.import_sessions(bundle, (), replace=True)
"""
    proc = subprocess.run(
        [sys.executable, "-c", worker, str(tmp_path), phase], capture_output=True, timeout=20
    )
    assert proc.returncode == 17, proc.stderr
    with SQLiteStore(tmp_path) as reopened:
        committed = phase == "committed"
        assert reopened.query.get_session("s").ui.title == ("incoming" if committed else "local")
        with reopened.resources.open("s", ref.resource_id) as file:
            assert file.read() == (b"new" if committed else b"old")
        assert not list((tmp_path / "trash" / "sessions").iterdir())
        assert reopened._db._conn.execute("SELECT count(*) FROM trash_trees").fetchone()[0] == 0


# Exit inside a real process, without sqlite3.close(), context managers, or a clean shutdown.
_CHILD = """
import os,sys
from pathlib import Path
from dataclasses import replace
from ouro.adapters.sqlite import SQLiteStore,history
from ouro.kernel.message import MessageRecord
from ouro.kernel.tool import ToolOutcomeRecord
from ouro.kernel.values import now
home,sid,rid,phase=sys.argv[1:]
store=SQLiteStore(Path(home))
run=store.query.get_run(sid,rid)
call=store.query.get_active_tool_batch(sid,rid).calls[0]
if phase=="start":
    store.ledger.commit_tool_batch(sid,run,calls=(replace(call,status="running",started_at=now()),),
                                   outcomes=())
elif phase=="outcome":
    store.ledger.commit_tool_batch(sid,run,calls=(),outcomes=(
        ToolOutcomeRecord(call.batch_id,call.tool_call_id,1,{"result":"paid"}),))
else:
    append=history.append_step
    def crash_mid_commit(*args):
        append(*args)
        os._exit(17)
    history.append_step=crash_mid_commit
    store.ledger.commit_tool_batch(sid,run,calls=(),outcomes=(),complete_batch_id="batch",messages=(MessageRecord("tool_result","paid"),))
os._exit(17)
"""


def test_process_death_before_outcome_before_frame_and_during_publication(tmp_path):
    with SQLiteStore(tmp_path) as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        run = store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
        call = ToolCallRecord("batch", "call", 1, "Charge", {"amount": 10})
        store.ledger.commit_tool_batch(sid, run, calls=(call,), outcomes=())
        batch = store.query.get_active_tool_batch(sid, run.run_id)
        assert batch is not None
        assert batch.recovery_state(batch.calls[0]) == "unstarted"
    for phase, expected in [
        ("start", "unknown_outcome"),
        ("outcome", "observed"),
        ("frame", "observed"),
    ]:
        result = subprocess.run(
            [sys.executable, "-c", _CHILD, str(tmp_path), sid, run.run_id, phase],
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 17, result.stderr
        with SQLiteStore(tmp_path) as store:
            batch = store.query.get_active_tool_batch(sid, run.run_id)
            assert batch is not None
            assert batch.recovery_state(batch.calls[0]) == expected
            assert not store.query.list_messages(sid).messages
            if phase == "start":
                with pytest.raises(ConflictError):
                    store.ledger.commit_tool_batch(
                        sid, run, calls=(replace(call, attempt=2),), outcomes=()
                    )
                with pytest.raises(ConflictError):
                    store.ledger.commit_tool_batch(
                        sid,
                        run,
                        calls=(),
                        outcomes=(),
                        complete_batch_id="batch",
                        messages=(MessageRecord("tool_result", "fake"),),
                    )
            else:
                assert batch.outcomes[0].result == {"result": "paid"}
    with SQLiteStore(tmp_path) as store:
        outcome = batch.outcomes[0]
        store.ledger.commit_tool_batch(sid, run, calls=(), outcomes=(outcome,))
        with pytest.raises(ConflictError):
            store.ledger.commit_tool_batch(
                sid, run, calls=(), outcomes=(replace(outcome, result={}),)
            )
        with pytest.raises(ConflictError):
            store.ledger.finish_run(sid, run.transition("completed"))
        store.ledger.commit_tool_batch(
            sid,
            run,
            calls=(),
            outcomes=(),
            complete_batch_id="batch",
            messages=(MessageRecord("tool_result", "paid"),),
        )
        assert store.query.get_active_tool_batch(sid, run.run_id) is None
        with pytest.raises(ConflictError):
            store.ledger.commit_tool_batch(sid, run, calls=(call,), outcomes=())
        store.ledger.finish_run(sid, run.transition("completed"))
        assert [m.content for m in store.query.list_messages(sid).messages] == ["paid"]


def test_approval_checkpoint_and_failed_attempt(store, sid):
    run = store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
    suspended = run.transition("suspended", suspend_reason="approval")
    call = ToolCallRecord(
        "batch",
        "call",
        1,
        "Write",
        {"path": "old"},
        status="waiting_approval",
        interaction={"kind": "approval"},
    )
    store.ledger.commit_tool_batch(sid, suspended, calls=(call,), outcomes=())
    assert store.query.get_run(sid, run.run_id).suspend_reason == "approval"
    assert store.query.get_active_tool_batch(sid, run.run_id).calls == (call,)
    resolved = replace(call, status="ready", interaction=None, arguments={"path": "new"})
    store.ledger.commit_tool_batch(sid, run, calls=(resolved,), outcomes=())
    with pytest.raises(ConflictError):
        store.ledger.commit_tool_batch(
            sid, run, calls=(replace(resolved, status="running"),), outcomes=()
        )
    failure = ToolOutcomeRecord("batch", "call", 1, {"error": "denied"}, True)
    with pytest.raises(ConflictError):
        store.ledger.commit_tool_batch(sid, run, calls=(), outcomes=(failure,))
    running = replace(resolved, status="running", started_at=run.created_at)
    store.ledger.commit_tool_batch(sid, run, calls=(running,), outcomes=())
    store.ledger.commit_tool_batch(sid, run, calls=(), outcomes=(failure,))
    retry = replace(resolved, attempt=2)
    with pytest.raises(ConflictError):
        store.ledger.commit_tool_batch(sid, run, calls=(retry,), outcomes=())
    batch = store.query.get_active_tool_batch(sid, run.run_id)
    assert batch is not None
    assert [batch.recovery_state(c) for c in batch.calls] == ["observed"]
    assert batch.calls[0].status == "completed" and batch.outcomes[0].is_error
    activity = store.query.get_active_tool_batch(sid, run.run_id, include_outcomes=False)
    assert activity.calls == batch.calls and not activity.outcomes


def test_concurrent_first_open_creates_one_schema_and_independent_sessions(tmp_path):
    barrier = Barrier(6)

    def open_session(i):
        barrier.wait(timeout=5)
        with SQLiteStore(tmp_path) as store:
            return store.ledger.create_session(SessionMeta(), SessionUiMeta(str(i))).meta.session_id

    with ThreadPoolExecutor(6) as pool:
        sessions = list(pool.map(open_session, range(6)))
    with closing(sqlite3.connect(tmp_path / "ouro.db")) as db, db:
        assert {r[0] for r in db.execute("select session_id from sessions")} == set(sessions)
        assert db.execute("pragma journal_mode").fetchone() == ("wal",)
        assert db.execute("pragma foreign_key_check").fetchall() == []


def test_unrecognized_database_is_rejected_without_upgrade(tmp_path):
    with closing(sqlite3.connect(tmp_path / "ouro.db")) as db, db:
        db.execute("create table old(data)")
        db.execute("insert into old values ('preserve')")
    with pytest.raises(ValueError, match="unrecognized"):
        SQLiteStore(tmp_path)
    with closing(sqlite3.connect(tmp_path / "ouro.db")) as db, db:
        assert db.execute("select * from old").fetchall() == [("preserve",)]
