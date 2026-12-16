import pytest

from ouro.kernel.message import ResourceRef
from ouro.kernel.program import (
    EXCHANGE_BYTES,
    FINAL_BYTES,
    LIMITS,
    MEDIA_BYTES,
    STEP_BYTES,
    ProgramError,
    charge,
    committed_decision,
    final_result,
    program_source,
    project,
    settled_prefix,
)
from ouro.kernel.tool import (
    ToolBatchView,
    ToolCallRecord,
    ToolDefinition,
    ToolOutcomeRecord,
    same_json,
    use_ptc,
)


def test_route_inherits_registration_and_uses_identity_for_both_overrides():
    for default in (True, False):
        tool = ToolDefinition("local", "", identity="owner.registered", ptc_by_default=default)
        assert not use_ptc(tool, False, {tool.identity: True})
        assert use_ptc(tool, True, {tool.name: not default}) is default
        assert use_ptc(tool, True, {tool.identity: not default}) is not default
    tool = ToolDefinition("other", "", batch_behavior="exclusive")
    assert use_ptc(tool, True, {}) and not use_ptc(tool, True, {"other": False})


@pytest.mark.parametrize(
    "left,right,equal",
    [
        ({"a": [1, {"b": True}], "c": None}, {"c": None, "a": [1.0, {"b": True}]}, True),
        ({"x": [True]}, {"x": [1]}, False),
        ([False], [0.0], False),
        ([1, 2], [2, 1], False),
        ([1], [1, None], False),
        ({}, [], False),
        ({"a": 1}, {"b": 1}, False),
    ],
)
def test_trace_is_json_semantic(left, right, equal):
    assert same_json(left, right) is same_json(right, left) is equal


def test_settled_prefix_joins_observations_by_attempt_and_stops_at_exclusive():
    def step(n):
        return ToolCallRecord(str(n), "c", n - 1, "Read", {}, status="completed").with_host(step=n)

    a, b = step(1), step(2)
    x, y = ToolOutcomeRecord(*a.key, {}, True), ToolOutcomeRecord(*b.key, {})
    batch = ToolBatchView((a, b), (y, x))
    assert settled_prefix(batch, 2) == ((a, x), (b, y))
    assert settled_prefix(batch, 1) == ((a, x),)
    for bad in (
        ToolBatchView((a, b), (x,)),
        ToolBatchView((b,), (y,)),
        ToolBatchView((a.with_host(exclusive=True), b), (x, y)),
    ):
        with pytest.raises(ProgramError):
            settled_prefix(bad, 2)


def test_exclusive_diagnostic_never_falls_back_to_raw_output():
    call = ToolCallRecord("b", "c", 1, "Plan", {}).with_host(step=2)
    result = ToolOutcomeRecord(
        *call.key,
        {"content": "secret", "structured": {"decision_summary": "secret"}},
    )
    text = committed_decision(call, result)
    assert "secret" not in text and "committed with success" in text


def test_utf8_limits_accept_exact_capacity_only():
    assert LIMITS.steps == 32 and EXCHANGE_BYTES == 8 * STEP_BYTES
    code = "文" * 5461 + "x"

    def source(s):
        return program_source(ToolCallRecord("b", "c", 0, "RunCode", {"code": s}))

    assert source(code) == code
    assert charge(EXCHANGE_BYTES - STEP_BYTES, STEP_BYTES) == EXCHANGE_BYTES
    text = "x" * (FINAL_BYTES - len('{"value":""}'))
    assert final_result({"value": text}, {})["content"] == '"' + text + '"'
    for call in (
        lambda: source(code + "x"),
        lambda: charge(0, STEP_BYTES + 1),
        lambda: charge(EXCHANGE_BYTES, 1),
        lambda: final_result({"value": text + "x"}, {}),
    ):
        with pytest.raises(ProgramError):
            call()


def test_files_and_media_must_be_owned_and_fit_the_distinct_delivery_budget():
    refs = {str(i): ResourceRef(str(i), 1, "private", "text/plain") for i in range(1, 18)}
    outcome = ToolOutcomeRecord("b", "c", 1, {"resource_refs": list(refs)})
    with pytest.raises(ProgramError):
        project(1, outcome, {}, {})
    delivered = {}
    data = project(1, outcome, refs, delivered)
    assert "private" not in str(data)
    assert final_result({"value": 0, "resources": ["1/3", "1/1", "1/3"]}, delivered) == {
        "content": "0",
        "resource_refs": ["3", "1"],
    }
    with pytest.raises(ProgramError):
        final_result({"value": 0, "resources": list(delivered)}, delivered)
    refs["1"] = ResourceRef("1", MEDIA_BYTES + 1, "large", "audio/wav")
    project(2, outcome, refs, delivered)
    with pytest.raises(ProgramError):
        final_result({"value": 0, "resources": ["2/1"]}, delivered)
