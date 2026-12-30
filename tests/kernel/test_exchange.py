from ouro.kernel.exchange import Watermarks, exchanges, render, watermarks
from ouro.kernel.message import MessageRecord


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
        MessageRecord("assistant", "partial", meta={"incomplete": True}),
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
