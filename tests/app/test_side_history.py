"""Side conversations consume complete, budgeted excerpts of committed source history."""

import pytest

from ouro.kernel.errors import ConflictError
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunRecord
from ouro.kernel.session import QueuedInput, SessionFork

from .support import Script, reply


def publish(h, sid, *messages, paused=False):
    run = h.store.ledger.start_run(sid, RunRecord(sid, 0), messages=messages, consumed_input_ids=())
    h.store.ledger.finish_run(
        sid,
        run.transition("terminated", termination_reason="paused")
        if paused
        else run.transition("completed"),
    )


def side_of(h, sid):
    side, _ = h.sessions.fork(SessionFork(sid, None, "side"))
    return side.meta.session_id


async def test_side_progress_advances_only_after_delivery_and_detects_rewritten_source(home):
    with home(Script(reply())) as h:
        sid = h.create()
        publish(h, sid, MessageRecord("user", "Initial"))
        side = side_of(h, sid)
        assert h.sessions.source_progress(sid, 80) is None
        assert h.sessions.source_progress(side, 80) is None
        first = MessageRecord("user", "x" * 800)
        second = MessageRecord("user", "Next" * 40)
        publish(h, sid, first, second)
        assert h.sessions.source_progress(side, 2) is None
        history = h.sessions.source_progress(side, 50)
        assert history == h.sessions.source_progress(side, 50)
        [entry] = history["entries"]
        assert entry["omitted"] and "exceeds the input budget" in entry["text"]
        assert entry["message_id"] == first.message_id
        await h.sessions.enqueue(side, QueuedInput({"text": "Update", "source_history": history}))
        assert (await h.engine.serve_one()).status == "completed"
        publish(h, side, *(MessageRecord("user", str(i)) for i in range(105)))
        remaining = h.sessions.source_progress(side, 100)
        assert remaining["after"]["message_id"] == first.message_id
        [entry] = remaining["entries"]
        assert entry["text"] == "[user] " + second.text and not entry["omitted"]
        h.sessions.truncate(sid, first.message_id, second.message_id)
        with pytest.raises(ConflictError, match="rewritten"):
            h.sessions.source_progress(side, 100)


@pytest.mark.parametrize("error", [False, True])
def test_side_receives_complete_tool_frames_and_visible_user_content(home, error):
    with home(Script()) as h:
        sid = h.create()
        side = side_of(h, sid)
        call = {"type": "tool_call", "tool_call_id": "one", "name": "Lookup", "arguments": {}}
        result = {
            "type": "tool_result",
            "tool_call_id": "one",
            "name": "Lookup",
            "is_error": error,
            "result": {"content": [{"type": "text", "text": "matched"}]},
        }
        publish(
            h,
            sid,
            MessageRecord("harness", "hidden"),
            MessageRecord("assistant", "interrupted", meta={"incomplete": True}),
            MessageRecord(
                "user",
                [
                    {"type": "text", "text": "Visible"},
                    {"type": "skill_activation", "name": "review"},
                    {"type": "image", "uri": "https://example.org/image.png"},
                ],
            ),
            MessageRecord("assistant", [call], turn_id="lookup"),
            MessageRecord("tool_result", [result], turn_id="lookup"),
            MessageRecord("assistant", [call], turn_id="unfinished"),
            paused=True,
        )
        progress = h.sessions.source_progress(side, 500)
        assert progress["after"] is None
        [frame] = progress["entries"]
        assert frame["text"].splitlines() == [
            "[user] Visible",
            "/review",
            "[image]",
            "[assistant] Lookup({})",
            "[Lookup error] matched" if error else "[Lookup result] matched",
        ]


def test_side_reads_all_source_pages_and_rejects_a_concurrent_history_cut(home, monkeypatch):
    with home(Script()) as h:
        sid = h.create()
        side = side_of(h, sid)
        messages = [MessageRecord("user", str(i)) for i in range(160)]
        publish(h, sid, *messages)
        progress = h.sessions.source_progress(side, 5000)
        assert [entry["message_id"] for entry in progress["entries"]] == [
            message.message_id for message in messages
        ]
        read = h.sessions.query.list_messages

        def read_after_cut(session_id, **options):
            if session_id == sid and options.get("after_seq"):
                h.sessions.truncate(sid, messages[-2].message_id, messages[-1].message_id)
            return read(session_id, **options)

        monkeypatch.setattr(h.sessions.query, "list_messages", read_after_cut)
        with pytest.raises(ConflictError, match="changed while reading"):
            h.sessions.source_progress(side, 5000)
