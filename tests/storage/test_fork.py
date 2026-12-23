import io

import pytest

from ouro.app.sessions.attachments import InputFiles
from ouro.kernel.context import CompactionRecord
from ouro.kernel.errors import ConflictError
from ouro.kernel.message import MessageRecord as Message
from ouro.kernel.run import RunRecord
from ouro.kernel.session import (
    ActiveMode,
    HistoryEdit,
    ModeMutation,
    QueuedInput,
    SessionFork,
    SessionListQuery,
    SessionMeta,
    SessionUiMeta,
)


@pytest.mark.parametrize("text", ["", "read this"])
async def test_editing_forked_input_also_removes_its_attachment_receipt(store, sid, text):
    ref = store.resources.put(sid, io.BytesIO(b"x"), name="note", media_type="text/plain")
    item = QueuedInput({"text": text, "resource_ids": [ref.resource_id]})
    store.ledger.enqueue_input(sid, item)
    frames = await InputFiles(store.resources, open).messages(sid, [item])
    run = store.ledger.start_run(
        sid, RunRecord(sid, 0), consumed_input_ids=(item.input_id,), messages=frames
    )
    store.ledger.finish_run(sid, run.transition("completed"))
    branch = store.ledger.create_session(
        SessionMeta(), SessionUiMeta(), fork=SessionFork(sid, None)
    ).meta.session_id
    messages = store.query.list_messages(branch).messages
    store.ledger.enqueue_input(
        branch,
        QueuedInput({"text": "edited"}),
        edit=HistoryEdit(messages[-1].message_id, 0, len(messages)),
    )
    assert not store.query.list_messages(branch).messages
    assert store.remove_resource(branch, ref.resource_id)
    assert store.resources.list(sid) == [ref]


def test_tool_boundary_copies_provenance_resources_and_survives_tree_removal(store, sid):
    ref = store.resources.put(
        sid, io.BytesIO(b"artifact"), name="artifact", media_type="text/plain"
    )
    question = Message("user", "Hello")
    call = Message(
        "assistant", [{"type": "tool_call", "tool_call_id": "c", "name": "read", "arguments": {}}]
    )
    note = Message("harness", "Observed")
    result = Message(
        "tool_result",
        [{"type": "tool_result", "tool_call_id": "c", "name": "read", "result": "Read"}],
        resource_ids=(ref.resource_id,),
    )
    extra = Message("user", "Next")
    run = store.ledger.start_run(
        sid,
        RunRecord(sid, 0),
        consumed_input_ids=(),
        messages=(question, call, note, result, extra),
    )
    store.ledger.finish_run(sid, run.transition("completed"))
    store.ledger.commit_compaction(sid, CompactionRecord(sid, 0, result.message_id, "summary"))

    def fork(kind):
        return store.ledger.create_session(
            SessionMeta(), SessionUiMeta(), fork=SessionFork(sid, call.message_id, kind)
        )

    branch, side = fork("branch"), fork("side")
    assert branch.lineage.fork_message_id == call.message_id
    assert side.lineage.fork_message_id == result.message_id
    for created in (branch, side):
        query = SessionListQuery(session_id=created.meta.session_id)
        [listed] = store.query.list_sessions(query)
        assert (
            listed.lineage
            == store.query.get_session(created.meta.session_id).lineage
            == created.lineage
        )
    messages = store.query.list_messages(branch.meta.session_id).messages
    assert [m.meta["source_message_id"] for m in messages] == [
        m.message_id for m in (question, call, note, result)
    ]
    assert all(
        m.run_id is None and m.turn_id is None and m.message_id != m.meta["source_message_id"]
        for m in messages
    )
    assert (
        store.query.list_compactions(branch.meta.session_id)[0].through_message_id
        == messages[-1].message_id
    )
    assert {
        r.session_id
        for r in store.query.list_sessions(
            SessionListQuery(tree_of=sid, archived=None, from_catalog=True)
        )
    } == {sid, branch.meta.session_id, side.meta.session_id}
    store.ledger.trash_tree(sid, (sid, side.meta.session_id))
    with store.resources.open(branch.meta.session_id, ref.resource_id) as blob:
        assert blob.read() == b"artifact"


@pytest.mark.parametrize("policy", ["copy", "reset", "reject"])
def test_mode_branch_policy_applies_to_the_historical_boundary(store, sid, policy):
    mode = ActiveMode(
        "m", "owner", "a", state={"value": 1}, branch_policy=policy, projection_tags=("managed",)
    )
    store.ledger.commit_mode_change(sid, (ModeMutation("m", None, mode),), expected_epoch=0)
    note = Message("harness", "Private", meta={"semantic_tag": "managed"})
    answer = Message("assistant", "Visible")
    run = store.ledger.start_run(
        sid, RunRecord(sid, 0), consumed_input_ids=(), messages=(note, answer)
    )
    store.ledger.finish_run(sid, run.transition("completed"))
    store.ledger.commit_mode_change(sid, (ModeMutation("m", mode.version, None),), expected_epoch=0)

    def fork(point):
        return store.ledger.create_session(
            SessionMeta(), SessionUiMeta(), fork=SessionFork(sid, point)
        )

    if policy == "reject":
        with pytest.raises(ConflictError, match="does not permit"):
            fork(answer.message_id)
        assert len(store.query.list_sessions(SessionListQuery())) == 1
    elif policy == "reset":
        with pytest.raises(ConflictError, match="reset"):
            fork(note.message_id)
        branch = fork(answer.message_id)
        assert [m.content for m in store.query.list_messages(branch.meta.session_id).messages] == [
            "Visible"
        ]
    else:
        branch = fork(note.message_id)
        assert branch.modes.modes == (mode,)


def test_fork_preserves_deduplicated_input_metadata(store, sid):
    import json

    from ouro.app.sessions.inputs import input_message
    from ouro.tui.runtime.decoders import input_payload

    long_text = "branch body " * 400
    item = QueuedInput(input_payload(long_text, (), (), (), [], None))
    store.ledger.enqueue_input(sid, item)
    msg = input_message(item)
    run = store.ledger.start_run(
        sid, RunRecord(sid, 0), consumed_input_ids=(item.input_id,), messages=(msg,)
    )
    store.ledger.finish_run(sid, run.transition("completed"))
    branch = store.ledger.create_session(
        SessionMeta(), SessionUiMeta(), fork=SessionFork(sid, None)
    ).meta.session_id
    [copied] = store.query.list_messages(branch).messages
    assert copied.meta["input"] == item.payload
    raw_meta = store._db._conn.execute(
        "SELECT meta_json FROM messages WHERE session_id=?", (branch,)
    ).fetchone()[0]
    assert len(raw_meta) < 512
    assert "content" not in json.loads(raw_meta)["input"]
