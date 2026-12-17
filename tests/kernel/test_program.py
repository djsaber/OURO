import json

import pytest

from ouro.kernel.message import ResourceRef
from ouro.kernel.ports.tools import ToolRequest
from ouro.kernel.program import (
    ProgramError,
    committed_decision,
    final_result,
    program_source,
    project,
    settled_prefix,
    validate_request,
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


def test_source_is_nonempty_utf8():
    def source(code):
        return program_source(ToolCallRecord("b", "c", 0, "RunCode", {"code": code}))

    text = "# " + "x" * 50000 + "\n42"
    assert source(text) == text
    for invalid in ("  ", "\ud800", None):
        with pytest.raises(ProgramError):
            source(invalid)


def test_nested_tuple_results_are_json_arrays_even_inside_the_resource_envelope():
    rows = ({"pair": (1, None)}, [("abc", False)])
    for result in (rows, {"value": rows}, {"value": rows, "resources": []}):
        assert json.loads(final_result(result, {})["content"]) == [
            {"pair": [1, None]},
            [["abc", False]],
        ]


@pytest.mark.parametrize(
    "bad,details",
    [
        ({"private"}, ("set", "list")),
        (float("nan"), ("finite",)),
        (float("inf"), ("finite",)),
        ({1: "private", "1": 2}, ("int", "string keys")),
        (b"private", ("bytes",)),
    ],
)
def test_invalid_result_locates_the_field_without_echoing_the_value(bad, details):
    with pytest.raises(ProgramError) as error:
        final_result({"value": {"rows": (0, {"a.b": bad})}}, {})
    assert error.value.code == "invalid_json"
    text = str(error.value)
    assert '$.rows[1]["a.b"]' in text and "private" not in text
    assert all(part in text for part in details)


def test_arguments_must_be_json_before_dispatch_and_replay():
    with pytest.raises(ProgramError, match=r"call\(\) at \$\.arguments\.rows\[0\].*tuple.*list"):
        validate_request(ToolRequest("lookup", {"rows": [(1, 2)]}))
    validate_request(ToolRequest("lookup", {"rows": [[1, 2]]}))
    with pytest.raises(ProgramError, match="UTF-8"):
        validate_request(ToolRequest("\ud800", {}))
    with pytest.raises(ProgramError, match="UTF-8"):
        final_result(("\ud800",), {})


def test_files_and_media_must_be_owned_and_are_deduplicated_in_order():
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
    assert final_result({"value": 0, "resources": list(delivered)}, delivered)[
        "resource_refs"
    ] == list(refs)
