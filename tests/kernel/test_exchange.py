from ouro.kernel.exchange import Watermarks, exchanges, render, watermarks
from ouro.kernel.message import MessageMeta, MessageRecord


def test_only_complete_public_groups_are_readable():
    request = {
        "type": "tool_call",
        "name": "Read",
        "tool_call_id": "one",
        "arguments": {"path": "data"},
    }
    result = {
        "type": "tool_result",
        "name": "Read",
        "tool_call_id": "one",
        "result": {"content": "raw"},
    }
    messages = [
        MessageRecord("harness", "hidden"),
        MessageRecord("assistant", "partial", meta=MessageMeta(incomplete=True)),
        MessageRecord("assistant", [request], turn_id="closed", reasoning_text="private"),
        MessageRecord("tool_result", [result], turn_id="closed"),
        MessageRecord("assistant", [request], turn_id="open"),
    ]
    [group] = exchanges(messages)
    assert group == tuple(messages[2:4])
    assert "Read ok" in render(group) and "raw" not in render(group)
    full = render(group, full=True)
    assert "data" in full and "raw" in full and "private" not in full


def test_notice_and_delivery_have_independent_revision_boundaries():
    seen = {"session_id": "target", "through_seq": 4, "message_id": "a"}
    notice = {"session_id": "target", "through_seq": 6, "message_id": "b", "notice": True}
    assert watermarks("target", [seen, notice], lambda *_: True) == Watermarks(4, 6)
    assert watermarks("target", [seen, notice], lambda n, _: n == 4) == Watermarks(
        4, 4, False, True
    )
    fresh = notice | {"through_seq": 2, "message_id": "c"}
    assert watermarks("target", [seen, notice, fresh], lambda _, i: i == "c") == Watermarks(
        0, 2, True
    )


def test_batch_materializes_references_and_notices_once_without_storage():
    from ouro.kernel.exchange import SessionWindow
    from ouro.kernel.session import (
        SessionLineage,
        SessionMeta,
        SessionModeState,
        SessionSnapshot,
        SessionState,
        SessionUiMeta,
    )
    from ouro.kernel.session_context import consume_inputs
    from ouro.kernel.values import now

    def snapshot(sid):
        return SessionSnapshot(
            SessionMeta(sid),
            SessionUiMeta(),
            SessionState("idle", None, 0, None, None, now()),
            SessionModeState(),
            SessionLineage("main", "side", None, None, 0, 0) if sid != "main" else None,
        )

    def observe(target, notice):
        message = MessageRecord("assistant", f"finding from {target}", seq=2)
        return SessionWindow(snapshot(target), Watermarks(revised=True), ((message,),))

    messages = tuple(
        MessageRecord(
            "user",
            text,
            input_id=text,
            meta=MessageMeta(
                session_input_source="user", references={"sessions": [{"session_id": "other"}]}
            ),
        )
        for text in ("one", "two")
    )
    notice, first, one, second, two = consume_inputs(snapshot("side"), messages, observe)
    assert notice.meta.semantic_tag == "session-update"
    assert "finding from main" not in notice.text
    assert "finding from other" in first.text and "history_revised" in first.text
    assert "No new messages" in second.text and "history_revised" not in second.text
    assert not second.meta.session_observations
    assert (one.input_id, two.input_id) == ("one", "two")
