from contextlib import nullcontext
from dataclasses import replace

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunRecord
from ouro.kernel.session import QueuedInput, SessionMeta, SessionUiMeta


@pytest.mark.parametrize("count", [6, 7])
def test_paging_backwards_restores_every_message_once_after_reopen(tmp_path, count):
    messages = tuple(MessageRecord("user", str(i)) for i in range(count))
    with SQLiteStore(tmp_path) as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=messages)

    with SQLiteStore(tmp_path) as reopened:
        before = None
        for end in range(count, 0, -3):
            page = reopened.query.list_messages(sid, before_seq=before, limit=3)
            expected = messages[max(0, end - 3) : end]
            assert [m.message_id for m in page.messages] == [m.message_id for m in expected]
            before = page.next_before_seq
            assert (before is None) == (end <= 3)


@pytest.mark.parametrize("separate_reader", [False, True])
@pytest.mark.parametrize("replacement_text", ["new", "replacement" * 200])
@pytest.mark.parametrize("append_more", [False, True])
def test_reader_follows_replaced_history_at_unchanged_tail_identity(
    tmp_path, separate_reader, replacement_text, append_more
):
    tail = MessageRecord("assistant", "same tail")
    with (
        SQLiteStore(tmp_path) as writer,
        SQLiteStore(tmp_path) if separate_reader else nullcontext(writer) as reader,
    ):
        sid = writer.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id

        def submit(epoch, text, messages):
            item = QueuedInput({"text": text})
            writer.ledger.enqueue_input(sid, item)
            body = MessageRecord("user", text, input_id=item.input_id)
            run = writer.ledger.start_run(
                sid,
                RunRecord(sid, epoch),
                consumed_input_ids=(item.input_id,),
                messages=(*messages, body),
            )
            writer.ledger.finish_run(sid, run.transition("completed"), messages=(tail,))
            return body, run

        keep = MessageRecord("harness", "retained")
        old, first = submit(0, "old", (keep,))
        assert reader.query.run_result(sid, first.run_id).message_id == tail.message_id
        assert (
            reader.query.list_messages(sid, message_id=old.message_id).messages[0].input_id
            == old.input_id
        )
        cut = writer.ledger.truncate_history(
            sid, before_message_id=old.message_id, expected_last_id=tail.message_id
        )
        new, second = submit(cut.history_epoch, replacement_text, ())
        if append_more:
            extra = writer.ledger.start_run(
                sid, RunRecord(sid, cut.history_epoch), consumed_input_ids=(), messages=()
            )
            writer.ledger.finish_run(
                sid, extra.transition("completed"), messages=(MessageRecord("assistant", "Extra"),)
            )
        assert not reader.query.list_messages(sid, message_id=old.message_id).messages
        assert (
            reader.query.list_messages(sid, message_id=keep.message_id).messages[0].text
            == "retained"
        )
        [actual] = reader.query.list_messages(sid, message_id=new.message_id).messages
        assert replace(actual, seq=0, run_id=None) == new
        assert actual.run_id == second.run_id
        assert reader.query.run_result(sid, first.run_id).message_id is None
        assert reader.query.run_result(sid, second.run_id).message_id == tail.message_id
        assert reader.query.input_receipt(sid, old.input_id).run_id == first.run_id
        assert reader.query.input_receipt(sid, new.input_id).run_id == second.run_id
