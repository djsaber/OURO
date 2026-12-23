from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.context import CompactionRecord, ModelRequestHeader
from ouro.kernel.errors import ConflictError, MissingRecordError
from ouro.kernel.message import MessageRecord
from ouro.kernel.ports.storage import message_text
from ouro.kernel.run import RunRecord
from ouro.kernel.session import (
    ActiveMode,
    ModeMutation,
    QueuedInput,
    SessionListQuery,
    SessionMeta,
    SessionUiMeta,
)


def test_run_result_references_final_assistant_frame_and_published_resources(store, sid):
    import io

    ref = store.resources.put(sid, io.BytesIO(b"result"), name="result", media_type="text/plain")
    first = MessageRecord("assistant", "Earlier reply.")
    tool = MessageRecord("tool_result", "Output", resource_ids=(ref.resource_id,))
    frame = MessageRecord(
        "assistant",
        [
            {"type": "text", "text": "  final\n"},
            {"type": "tool_call", "name": "Read", "arguments": {}},
            {"type": "text", "text": "answer  "},
        ],
    )
    partial = MessageRecord("assistant", "partial", meta={"incomplete": True})
    run = store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=(first,))
    supplied_resource = store.resources.put(
        sid, io.BytesIO(b"example"), name="example", media_type="text/plain"
    )
    example = MessageRecord(
        "assistant", "Example", input_id="guide", resource_ids=(supplied_resource.resource_id,)
    )
    store.ledger.enqueue_input(
        sid, QueuedInput({"text": "Example"}, input_id="guide", mode="steer")
    )
    store.ledger.commit_turn_step(sid, run, messages=(tool, frame, partial, example))
    outcome = store.query.run_result(sid, run.run_id)
    assert outcome.message_id == frame.message_id
    assert outcome.resource_ids == (ref.resource_id,)
    assert message_text(store.query, sid, outcome.message_id) == "  final\nanswer  "


def test_session_metadata_and_keyset_paging(store, sid):
    meta = store.ledger.update_metadata(
        sid, meta={"workspace": "/w", "reasoning": {"level": "high"}}
    )
    assert meta.meta.workspace == "/w"
    store.ledger.update_metadata(sid, ui={"pinned": True, "tags": ("work",)})
    other = store.ledger.create_session(SessionMeta(), SessionUiMeta("other"))
    assert [s.session_id for s in store.query.list_sessions(SessionListQuery())] == [
        sid,
        other.meta.session_id,
    ]
    store.ledger.update_metadata(other.meta.session_id, ui={"archived": True})
    assert [s.title for s in store.query.list_sessions(SessionListQuery(archived=True))] == [
        "other"
    ]
    assert store.query.get_session(sid).ui.tags == ("work",)
    messages = tuple(MessageRecord("user", str(i)) for i in range(5))
    run = store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=messages)
    page = store.query.list_messages(sid, limit=2)
    assert [m.seq for m in page.messages] == [4, 5]
    store.ledger.commit_turn_step(sid, run, messages=(MessageRecord("assistant", "next"),))
    remaining = store.query.list_messages(sid, before_seq=page.next_before_seq, limit=3)
    assert [m.content for m in remaining.messages] == ["0", "1", "2"]
    assert remaining.next_before_seq is None
    with pytest.raises(ValueError, match="message page limit must be positive"):
        store.query.list_messages(sid, limit=0)
    with pytest.raises(MissingRecordError):
        store.query.list_messages("missing")


def test_queue_coalescing_and_start_are_atomic(store, sid, tmp_path):
    item = QueuedInput({"text": "hello"})
    original = QueuedInput({"text": "superseded"})
    store.ledger.enqueue_input(sid, original, coalesce_key="wake")
    store.ledger.enqueue_input(sid, item, coalesce_key="wake")
    assert store.ledger.enqueue_input(sid, original, coalesce_key="wake").status == "cancelled"
    assert store.query.list_queued_inputs(sid) == [item]
    other = QueuedInput({})
    store.ledger.enqueue_input(sid, other)
    assert store.ledger.cancel_queued_input(sid, other.input_id)
    assert not store.ledger.cancel_queued_input(sid, other.input_id)
    msg = MessageRecord("user", "hello", input_id=item.input_id)
    run = RunRecord(sid, 0)
    with pytest.raises(ConflictError):
        store.ledger.start_run(sid, run, consumed_input_ids=(item.input_id,), messages=(msg, msg))
    with SQLiteStore(tmp_path) as reader:
        assert reader.query.get_session(sid).state.status == "idle"
        assert reader.query.list_queued_inputs(sid) == [item]
        assert not reader.query.list_messages(sid).messages
        with pytest.raises(MissingRecordError):
            reader.query.get_run(sid, run.run_id)
    run = store.ledger.start_run(sid, run, consumed_input_ids=(item.input_id,), messages=(msg,))
    assert store.ledger.enqueue_input(sid, item, coalesce_key="wake").status == "consumed"
    with pytest.raises(ConflictError):
        store.ledger.finish_run(
            sid, run.transition("completed"), next_input=replace(item, payload={})
        )
    assert store.query.get_session(sid).state.active_run_id == run.run_id
    followup = QueuedInput({"text": "again"})
    store.ledger.finish_run(sid, run.transition("completed"), next_input=followup)
    assert store.query.list_queued_inputs(sid) == [followup]


def test_initial_input_rolls_back_session_on_rejected_epoch(store):
    meta = SessionMeta()
    with pytest.raises(ConflictError):
        store.ledger.create_session(meta, SessionUiMeta(), QueuedInput({}, history_epoch=1))
    assert not store.query.list_sessions(SessionListQuery())
    item = QueuedInput({"text": "initial"})
    store.ledger.create_session(meta, SessionUiMeta(), item)
    assert store.query.list_queued_inputs(meta.session_id) == [item]


def test_mode_cas_from_two_connections(store, sid, tmp_path):
    barrier = Barrier(2)

    def activate(owner):
        with SQLiteStore(tmp_path) as writer:
            mode = ActiveMode("goal", owner, owner, "primary")
            barrier.wait(5)
            try:
                writer.ledger.commit_mode_change(
                    sid, (ModeMutation("goal", None, mode),), expected_epoch=0
                )
            except ConflictError:
                return None
            return mode

    with ThreadPoolExecutor(2) as pool:
        winners = [m for m in pool.map(activate, ("one", "two")) if m]
    assert len(winners) == 1
    assert store.query.get_session(sid).modes.modes == tuple(winners)


def test_undo_restores_exact_message_mode_boundary_and_preserves_audit(store, sid):
    first, pivot, last = (MessageRecord("user", s) for s in ("keep", "cut", "discard"))
    run = store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
    goal = ActiveMode("goal", "owner", "a", "primary", {"step": 1})
    header = ModelRequestHeader("req", "route", {"inputs": ["keep"]})
    changes = (
        ModeMutation("goal", None, goal, first.message_id),
        ModeMutation("goal", goal.version, replace(goal, state={"step": 2}), pivot.message_id),
    )
    store.ledger.commit_turn_step(
        sid, run, messages=(first, pivot, last), mode_updates=changes, request_header=header
    )
    assert store.query.get_latest_request(sid).header == header
    first_compact = CompactionRecord(sid, 0, first.message_id, "keep")
    last_compact = CompactionRecord(
        sid, 0, last.message_id, "all", previous_id=first_compact.compaction_id
    )
    store.ledger.commit_compaction(sid, first_compact)
    with pytest.raises(ConflictError):
        store.ledger.commit_compaction(sid, first_compact)
    store.ledger.commit_compaction(sid, last_compact)

    def undo(expected):
        return store.ledger.truncate_history(
            sid, before_message_id=pivot.message_id, expected_last_id=expected
        )

    with pytest.raises(ConflictError):
        undo(last.message_id)
    suspended = run.transition("suspended", suspend_reason="approval")
    store.ledger.commit_turn_step(sid, suspended, messages=())
    user = QueuedInput({"text": "later"})
    store.ledger.enqueue_input(sid, user)
    store.ledger.enqueue_input(sid, QueuedInput({}, source="plugin", history_epoch=0))
    with pytest.raises(ConflictError):
        undo(first.message_id)
    result = undo(last.message_id)
    assert (result.removed_count, result.last_retained_id, result.history_epoch) == (
        2,
        first.message_id,
        1,
    )
    detail = store.query.get_session(sid)
    assert store.query.list_messages(sid).history_epoch == 1
    assert detail.modes.modes == (goal,)
    assert detail.state.active_run_id is None
    audit = store.query.get_run(sid, run.run_id)
    assert (audit.status, audit.termination_reason, audit.suspend_reason) == (
        "terminated",
        "aborted",
        None,
    )
    assert detail.state.active_compaction_id == first_compact.compaction_id
    assert store.query.get_latest_request(sid) is None
    assert store.query.list_compactions(sid) == [first_compact, last_compact]
    assert store.query.list_queued_inputs(sid) == [user]
    assert [m.message_id for m in store.query.list_messages(sid).messages] == [first.message_id]
    with pytest.raises(ConflictError):
        store.ledger.commit_mode_change(sid, (), expected_epoch=0)
    with pytest.raises(ConflictError):
        store.ledger.commit_turn_step(sid, suspended.transition("running"), messages=())


def test_failed_turn_rolls_back_messages_header_and_mode(store, sid):
    run = store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
    msg = MessageRecord("assistant", "one")
    header = ModelRequestHeader("h", "route")
    store.ledger.commit_turn_step(sid, run, messages=(), request_header=header)
    change = ModeMutation("plan", None, ActiveMode("plan", "owner", "a"), msg.message_id)
    with pytest.raises(ConflictError):
        store.ledger.commit_turn_step(
            sid, run, messages=(msg,), mode_updates=(change,), request_header=header
        )
    assert not store.query.list_messages(sid).messages
    assert not store.query.get_session(sid).modes.modes


def test_metadata_keys_are_checked_before_loading_the_session(store):
    with pytest.raises(ValueError, match="unsupported"):
        store.ledger.update_metadata("missing", ui={"status": "running"})
    with pytest.raises(ValueError, match="unsupported"):
        store.ledger.update_metadata("missing", meta={"title": "text"})


def test_coalescing_preserves_position_and_isolates_activation_owners(store, sid):
    first = QueuedInput({"n": 1}, owner_activation_id="a")
    independent = QueuedInput({"n": 2}, owner_activation_id="b")
    latest = QueuedInput({"n": 3}, owner_activation_id="a")
    for entry in (first, independent, latest):
        store.ledger.enqueue_input(sid, entry, coalesce_key="progress")
    assert store.query.list_queued_inputs(sid) == [latest, independent]


def test_assistant_message_header_and_usage_roll_back_together(store, sid):
    from dataclasses import replace

    from ouro.kernel.context import ModelRequestHeader
    from ouro.kernel.usage import UsageEntry

    run = store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
    header = ModelRequestHeader("request", "model")
    store.ledger.commit_turn_step(sid, run, messages=(), request_header=header)
    usage = UsageEntry("request", "provider", "model", 15, 3, sid, run.run_id, sid)
    with pytest.raises(ConflictError):
        store.ledger.commit_turn_step(
            sid,
            run,
            messages=(MessageRecord("assistant", "answer"),),
            request_header=replace(header, usage=usage),
        )
    assert store.query.list_messages(sid).messages == ()
    assert store.usage.query_run_usage(run.run_id).requests == 0


def test_missing_mode_snapshot_cannot_silently_reset_the_session(store, sid):
    db = store._db._conn
    db.execute("PRAGMA foreign_keys=OFF")
    try:
        db.execute("UPDATE sessions SET mode_version=1 WHERE session_id=?", (sid,))
    finally:
        db.execute("PRAGMA foreign_keys=ON")
    with pytest.raises(ValueError, match="Missing active mode"):
        store.query.get_session(sid)
    with pytest.raises(ValueError, match="Missing active mode"):
        store.ledger.commit_mode_change(sid, (), expected_epoch=0)


def test_nullable_mode_version_skips_empty_snapshots_and_restores_across_release(store, sid):
    def head_and_count():
        return tuple(
            store._db._conn.execute(
                "SELECT mode_version, (SELECT count(*) FROM mode_versions WHERE session_id=?) "
                "FROM sessions WHERE session_id=?",
                (sid, sid),
            ).fetchone()
        )

    assert head_and_count() == (None, 0)
    first = MessageRecord("user", "before mode")
    second = MessageRecord("user", "during mode")
    third = MessageRecord("user", "after release")
    goal = ActiveMode("goal", "owner", "act1", "primary", {"step": 1})
    run = store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=(first,))
    store.ledger.commit_turn_step(
        sid, run, messages=(), mode_updates=(ModeMutation("goal", None, goal),)
    )
    store.ledger.commit_turn_step(sid, run, messages=(second,))
    store.ledger.commit_turn_step(
        sid,
        run,
        messages=(),
        mode_updates=(ModeMutation("goal", goal.version, None, release_activation="act1"),),
    )
    assert head_and_count() == (None, 1)
    store.ledger.finish_run(sid, run.transition("completed"), messages=(third,))

    # Reactivating after release allocates version 2 without colliding with historical version 1.
    plan = ActiveMode("plan", "owner", "act2", "primary", {"step": 1})
    store.ledger.commit_mode_change(sid, (ModeMutation("plan", None, plan),), expected_epoch=0)
    assert head_and_count() == (2, 2)

    # Undo restores NULL -> goal -> NULL across the three message boundaries.
    cut = store.ledger.truncate_history(
        sid, before_message_id=third.message_id, expected_last_id=third.message_id
    )
    assert not cut.modes.modes
    assert head_and_count() == (None, 2)
    cut2 = store.ledger.truncate_history(
        sid, before_message_id=second.message_id, expected_last_id=second.message_id
    )
    assert cut2.modes.modes == (goal,)
    assert head_and_count() == (1, 2)
    cut3 = store.ledger.truncate_history(
        sid, before_message_id=first.message_id, expected_last_id=first.message_id
    )
    assert not cut3.modes.modes
    assert head_and_count() == (None, 2)
