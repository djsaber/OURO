from dataclasses import replace

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.errors import ConflictError
from ouro.kernel.run import RunRecord
from ouro.kernel.session import SessionMeta, SessionUiMeta


@pytest.mark.parametrize("wait", ["approval", "user_input", "child_wait"])
@pytest.mark.parametrize("reason", ["aborted", "failed", "paused", None])
def test_run_and_session_publish_one_owner_until_settlement(tmp_path, wait, reason):
    with SQLiteStore(tmp_path) as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        queued = store.ledger.start_run(
            sid, RunRecord(sid, 0), consumed_input_ids=(), messages=(), queued=True
        )
        assert store.query.get_session(sid).state.active_run_id == queued.run_id
        running = queued.transition("running")
        store.ledger.commit_turn_step(sid, running, messages=())
        suspended = running.transition("suspended", suspend_reason=wait)
        store.ledger.commit_tool_batch(sid, suspended, calls=(), outcomes=())
        assert store.query.get_session(sid).state.status == "suspended"
        assert store.query.get_session(sid).state.active_run_id == queued.run_id
        ready = suspended.transition("running")
        store.ledger.commit_turn_step(sid, ready, messages=())
        terminal = (
            ready.transition("terminated", termination_reason=reason)
            if reason
            else ready.transition("completed")
        )
        store.ledger.finish_run(sid, terminal)
        head = store.query.get_session(sid).state
        assert head.active_run_id is None and head.status == (
            "failed" if reason == "failed" else "idle"
        )
        assert store.query.get_run(sid, queued.run_id).status == terminal.status
        with pytest.raises(ConflictError):
            store.ledger.commit_turn_step(sid, ready, messages=())


@pytest.mark.parametrize("field", ["run_id", "session_id", "history_epoch"])
def test_transition_cannot_change_durable_ownership(tmp_path, field):
    with SQLiteStore(tmp_path) as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        original = store.ledger.start_run(
            sid, RunRecord(sid, 0), consumed_input_ids=(), messages=()
        )
        wrong = replace(original, **{field: "elsewhere" if field.endswith("id") else 2})
        with pytest.raises(ConflictError):
            store.ledger.commit_turn_step(sid, wrong, messages=())
        assert store.query.get_run(sid, original.run_id) == original
