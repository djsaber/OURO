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


def test_input_metadata_round_trips_caller_keys_and_content_only_blocks(tmp_path):
    blocks = [{"type": "text", "text": "prompt" * 200}]
    messages = (
        MessageRecord("user", blocks, meta={"input": {"content": blocks}}),
        *(
            MessageRecord(
                "user", "rewritten", meta={"input": {"text": "original"}, "_input_elided": value}
            )
            for value in ("text", None, ["content"], {"value": "text"})
        ),
    )
    with SQLiteStore(tmp_path) as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        run = store.ledger.start_run(
            sid, RunRecord(sid, 0), consumed_input_ids=(), messages=messages
        )
        store.ledger.finish_run(sid, run.transition("completed"))
        with (
            store.query.export_session_bundle(sid) as bundle,
            SQLiteStore(tmp_path / "copy") as copy,
        ):
            copy.query.import_session_bundle(bundle)
            loaded = copy.query.list_messages(sid).messages
            assert tuple(replace(m, seq=0, run_id=None) for m in loaded) == messages
            assert loaded[0].content[0] is not loaded[0].meta["input"]["content"][0]


def test_input_metadata_deduplicates_plain_and_single_block_bodies_losslessly(tmp_path):
    import json
    import sqlite3
    from contextlib import closing

    from ouro.app.sessions.inputs import input_message
    from ouro.tui.runtime.decoders import input_payload

    long_text = "explain architecture " * 400
    plain_item = QueuedInput({"text": long_text})
    tui_item = QueuedInput(input_payload(long_text, (), (), (), [], None))
    rewritten_item = QueuedInput({"text": "original prompt"})
    short_item = QueuedInput(input_payload("short", (), (), (), [], None))
    plain_msg = input_message(plain_item)
    tui_msg = input_message(tui_item)
    rewritten_msg = replace(input_message(rewritten_item), content=long_text)
    short_msg = input_message(short_item)
    items = (plain_item, tui_item, rewritten_item, short_item)
    messages = (plain_msg, tui_msg, rewritten_msg, short_msg)

    with SQLiteStore(tmp_path) as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        for item in items:
            store.ledger.enqueue_input(sid, item)
        run = store.ledger.start_run(
            sid,
            RunRecord(sid, 0),
            consumed_input_ids=tuple(item.input_id for item in items),
            messages=messages,
        )
        store.ledger.finish_run(sid, run.transition("completed"))
        loaded = store.query.list_messages(sid).messages
        assert tuple(replace(m, seq=0, run_id=None) for m in loaded) == messages
        # Restored content blocks must not alias msg.content.
        assert loaded[1].content is not loaded[1].meta["input"]["content"]
        # Archive export/import round-trips identically.
        with (
            store.query.export_session_bundle(sid) as bundle,
            SQLiteStore(tmp_path / "copy") as copy,
        ):
            copy.query.import_session_bundle(bundle)
            assert copy.query.list_messages(sid).messages == loaded

    with closing(sqlite3.connect(tmp_path / "ouro.db")) as db:
        metas = dict(db.execute("SELECT message_id, meta_json FROM messages").fetchall())
    assert len(metas[plain_msg.message_id]) < 512
    assert len(metas[tui_msg.message_id]) < 512
    assert "text" not in json.loads(metas[plain_msg.message_id])["input"]
    assert "content" not in json.loads(metas[tui_msg.message_id])["input"]
    assert json.loads(metas[rewritten_msg.message_id])["input"]["text"] == "original prompt"
    assert json.loads(metas[short_msg.message_id]) == short_msg.meta
