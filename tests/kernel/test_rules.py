from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from itertools import permutations
from unittest.mock import AsyncMock

import pytest

from ouro.kernel.driver import (
    DriverFinished,
    DriverResponse,
    DriverSuspended,
    DriverToolResult,
    InnerAgentLoop,
    ModelOutputRejected,
)
from ouro.kernel.errors import ConflictError
from ouro.kernel.message import MessageRecord, context_frames
from ouro.kernel.run import TOOL_EXECUTION_FAILED, RunBudget, RunCheckpoint, RunRecord
from ouro.kernel.schedule import TaskSchedule, next_occurrence
from ouro.kernel.session import ActiveMode, ModeMutation, SessionMeta, SessionModeState
from ouro.kernel.submission import Submission
from ouro.kernel.tool import (
    CallStatus,
    ToolCallRecord,
    ToolDefinition,
    diagnostic,
    primary_tool_wait,
)
from ouro.kernel.usage import UsageEntry


def test_states_have_distinct_wait_and_terminal_reasons():
    run = RunRecord("s", 0)
    with pytest.raises(ConflictError):
        run.transition("completed")
    executing = run.transition("running")
    with pytest.raises(ValueError, match="wait reason"):
        executing.transition("suspended")
    waiting = executing.transition("suspended", suspend_reason="user_input")
    assert waiting.transition("running").suspend_reason is None
    ended = waiting.transition("terminated", termination_reason="paused")
    assert ended.suspend_reason is None
    with pytest.raises(ConflictError):
        ended.transition("running")


def test_run_budget_rejects_zero_elapsed_time():
    with pytest.raises(ValueError, match="budget limits must be positive"):
        RunBudget(max_elapsed_seconds=0)


def test_session_ancestry_must_match_its_kind():
    with pytest.raises(ValueError, match="child session requires"):
        SessionMeta(kind="subagent")
    with pytest.raises(ValueError, match="primary session must be its own root"):
        SessionMeta(parent_session_id="parent")


@pytest.mark.parametrize(
    "change",
    [{"mode_id": ""}, {"owner_id": ""}, {"activation_id": ""}, {"revision": -1}],
)
def test_invalid_mode_is_rejected_before_persistence(change):
    with pytest.raises(ValueError):
        replace(ActiveMode("goal", "owner", "a"), **change)


def test_mode_compare_and_swap_is_immutable_and_exclusive():
    goal = ActiveMode("goal", "author", "a", "primary")
    plan = ActiveMode("plan", "plan-owner", "b", "primary")
    with pytest.raises(ConflictError, match="duplicate"):
        SessionModeState((goal, replace(goal, activation_id="c", exclusive_domain=None)))
    with pytest.raises(ConflictError, match="exclusive"):
        SessionModeState((goal, plan))
    activate = ModeMutation("goal", None, goal)
    empty = SessionModeState()
    state = empty.apply((activate,))
    assert not empty.modes
    with pytest.raises(ConflictError):
        state.apply((ModeMutation("plan", None, plan),))
    with pytest.raises(ConflictError):
        state.apply((ModeMutation("goal", goal.version, replace(goal, owner_id="other")),))
    updated = state.apply((ModeMutation("goal", goal.version, replace(goal, state={"step": 1})),))
    assert updated.modes[0].version == ("a", 1)
    with pytest.raises(ConflictError):
        updated.apply((ModeMutation("goal", goal.version, None),))
    assert state.apply(
        (ModeMutation("goal", goal.version, None), ModeMutation("plan", None, plan))
    ).modes == (plan,)


def test_wait_reason_is_independent_of_completion_order():
    statuses: tuple[CallStatus, ...] = ("waiting_child", "waiting_user", "waiting_approval")
    for order in permutations(statuses):
        assert primary_tool_wait(order) == "approval"
    assert primary_tool_wait(["waiting_user", "waiting_child"]) == "child_wait"
    assert primary_tool_wait(["waiting_user"]) == "user_input"
    assert primary_tool_wait(["completed"]) is None


def test_resumed_tool_keeps_the_original_start_and_reported_end():
    start = datetime(2026, 8, 26, tzinfo=UTC)
    call = ToolCallRecord("batch", "call", 0, "AskUser").start(start)
    waiting = call.wait("waiting_user", "resume", {})
    resumed = waiting.start(start + timedelta(seconds=2))
    end = (start + timedelta(seconds=3)).isoformat()
    result = resumed.outcome({"content": "yes", "ended_at": end})
    assert resumed.started_at == start
    assert result.result["ended_at"] == end


def test_legacy_unavailable_binding_stays_local_to_the_rejected_call():
    binding = ToolDefinition("Read", "read").binding
    facts = {
        "producer": "driver",
        "phase": "tools",
        "next_index": 0,
        "submission": {
            "id": "s",
            "turn_id": "t",
            "bindings": {"Missing": None, "Read": binding},
            "items": [
                {"batch": "a", "id": "1", "name": "Missing", "arguments": {}},
                {"batch": "b", "id": "2", "name": "Read", "arguments": {}},
            ],
        },
    }
    plan = Submission.restore(facts, None)
    rejected, admitted = plan.calls
    assert diagnostic(rejected).result["content"] == "unknown tool: Missing"
    assert admitted.status == "ready" and admitted.binding == binding
    assert Submission.restore(plan.checkpoint() | {"phase": "tools"}, None) == plan


@pytest.mark.parametrize("exclusive", [False, True])
def test_admission_round_trip_keeps_batch_and_name_decisions_separate(exclusive):
    tool = ToolDefinition("Native", "native", batch_behavior="exclusive" if exclusive else "serial")
    names = ["Indirect", "Native", "Indirect", "Missing"]
    plan = Submission.admit(
        tuple(ToolCallRecord("b", str(i), i, name) for i, name in enumerate(names)),
        {"Native": tool},
        1,
        unavailable_hint=lambda name: "Use the other entry." if name == "Indirect" else None,
    )
    facts = plan.checkpoint() | {"phase": "tools"}
    assert facts["submission"]["admissions"] == {
        "Indirect": "Use the other entry.",
        "Native": tool.binding,
        "Missing": None,
    }
    restored = Submission.restore(facts, None)
    assert restored == plan
    if exclusive:
        assert all(c.host["error_code"] == "exclusive_conflict" for c in restored.calls)
    else:
        assert restored.calls[1].status == "ready"
        assert diagnostic(restored.calls[0]).result["content"] == "Use the other entry."


def test_skipped_group_reports_interruption_before_any_admission_error():
    plan = Submission.admit(
        (ToolCallRecord("b", "1", 0, "Write"), ToolCallRecord("b", "2", 1, "Missing")),
        {"Write": ToolDefinition("Write", "write")},
        1,
    )
    facts = plan.advance(plan.checkpoint(), 1, skipped="Previous outcome unknown.")
    [skipped] = plan.skipped_calls(facts)
    result = diagnostic(skipped).result
    assert result["structured"]["error_code"] == "aborted"
    assert result["content"] == "Previous outcome unknown."


def test_context_budget_keeps_unresolved_tool_frame_and_user_batch_together():
    user = MessageRecord("user", "ask")
    call = MessageRecord("assistant", [{"type": "tool_call", "tool_call_id": "c"}], turn_id="t")
    wrong = MessageRecord(
        "tool_result", [{"type": "tool_result", "tool_call_id": "c"}], turn_id="other"
    )
    next_user = MessageRecord("user", "next")
    assert context_frames((user, call, wrong, next_user))[0].messages == (
        user,
        call,
        wrong,
        next_user,
    )
    result = replace(wrong, turn_id="t")
    partner = replace(next_user, meta={"session_input_batch_id": "batch"})
    bundled = replace(user, meta=partner.meta)
    assert [f.messages for f in context_frames((user, call, result, partner, bundled))] == [
        (user, call, result),
        (partner, bundled),
    ]


@pytest.mark.parametrize(
    ("frequency", "options", "expected"),
    [
        ("daily", {}, datetime(2026, 1, 30, 9, tzinfo=UTC)),
        ("weekdays", {}, datetime(2026, 1, 30, 9, tzinfo=UTC)),
        ("weekly", {"weekdays": (0,)}, datetime(2026, 2, 2, 9, tzinfo=UTC)),
        ("monthly", {"month_day": 31}, datetime(2026, 1, 31, 9, tzinfo=UTC)),
        ("custom", {"unit": "minutes", "interval": 5}, datetime(2026, 1, 30, 8, 5, tzinfo=UTC)),
        ("hourly", {}, datetime(2026, 1, 30, 9, tzinfo=UTC)),
    ],
)
def test_schedule_next_occurrence(frequency, options, expected):
    start = datetime(2026, 1, 30, 8, tzinfo=UTC)
    schedule = TaskSchedule(frequency, start, **options)
    assert next_occurrence(schedule, start) == expected
    assert next_occurrence(replace(schedule, ends_at=start), start) is None


def test_schedule_skips_dst_gap_and_second_fold():
    start = datetime(2026, 3, 7, 12, tzinfo=UTC)
    schedule = TaskSchedule("daily", start, timezone="America/New_York", at=time(2, 30))
    assert next_occurrence(schedule, start) == datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
    fold = replace(schedule, at=time(1, 30))
    first = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    assert next_occurrence(fold, first, inclusive=True) == first
    assert next_occurrence(fold, first) == first + timedelta(hours=25)


def test_usage_scopes_and_amounts():
    with pytest.raises(ValueError, match="model usage requires"):
        UsageEntry("id", "provider", "model", 1, 2)
    with pytest.raises(ValueError, match="extension usage requires owner"):
        UsageEntry("id", "provider", "model", 1, 2, purpose="plugin")
    entry = UsageEntry("id", "provider", "model", 1, 2, purpose="plugin", owner_id="owner")
    with pytest.raises(ValueError, match="extension usage"):
        replace(entry, run_id="unrelated")
    with pytest.raises(ValueError, match="negative usage"):
        replace(entry, input_tokens=-1)


async def test_driver_retries_rejected_output_and_observes_finish_hook():
    context = AsyncMock()
    response = DriverResponse("final", "done")
    context.request_model.side_effect = [
        ModelOutputRejected(),
        DriverResponse("r", "", (ToolCallRecord("b", "c", 1, "Do"),)),
        response,
        response,
    ]
    context.execute_model_tools.return_value = DriverToolResult(False)
    decision = AsyncMock(side_effect=[False, True])
    assert await InnerAgentLoop(decision)(context, None) == DriverFinished("done", "final")
    context.execute_model_tools.assert_awaited_once_with("r", checkpoint="turn")
    context.request_model.side_effect = [
        DriverResponse("r", "", (ToolCallRecord("b", "c", 1, "Do"),))
    ]
    context.execute_model_tools.return_value = DriverToolResult(True)
    assert await InnerAgentLoop(decision)(context, None) == DriverSuspended()


def test_budget_intersection_and_decision_at_next_model_boundary():
    proposed = RunBudget(max_input_tokens=12, max_output_tokens=10, max_elapsed_seconds=3)
    effective = proposed.constrained_by(RunBudget(max_model_rounds=2, max_input_tokens=8))
    assert (effective.max_input_tokens, effective.max_model_rounds, proposed.max_input_tokens) == (
        8,
        2,
        12,
    )
    base = {"next_model_round": 2, "input_tokens": 7, "output_tokens": 9, "elapsed_seconds": 2}
    assert effective.exceeded_reason(**base) is None
    for field, value, reason in [
        ("next_model_round", 3, "model_rounds"),
        ("input_tokens", 8, "input_tokens"),
        ("output_tokens", 10, "output_tokens"),
        ("elapsed_seconds", 3, "elapsed_time"),
    ]:
        assert effective.exceeded_reason(**(base | {field: value})) == reason


def test_run_checkpoint_transitions_and_lossless_round_trip():
    raw = {
        "phase": "model_tools",
        "rounds": 2,
        "model_route": "openai/gpt",
        "provider_id": "openai",
        "endpoint_id": "gpt",
        "model_id": "gpt-5",
        "request_id": "req_1",
        "message_id": "msg_1",
        "producer": "model",
        "driver": "turn",
        "next_index": 0,
        "submission": {"id": "msg_1", "turn_id": "req_1", "bindings": {}},
        "settling_batch_id": "batch_1",
        "error_code": TOOL_EXECUTION_FAILED,
        "tool_count": 3,
        "custom_fact": "kept",
        "media_elided_through_seq": None,
    }
    checkpoint = RunCheckpoint(raw)
    assert checkpoint.to_dict() == raw
    assert checkpoint.has_active_tools and checkpoint.rounds == 2

    started = checkpoint.begin_request(
        {"provider_id": "anthropic", "endpoint_id": "sonnet", "model_id": "claude"},
        rounds=3,
        request_id="req_2",
        mode_activations=["mode_1"],
        media_elided_through_seq=4,
    )
    assert started.phase == "request"
    assert started.rounds == 3
    saved = started.to_dict()
    assert saved["tool_count"] == 3
    assert (
        not {"submission", "settling_batch_id", "producer", "driver", "error_code"} & saved.keys()
    )
    assert saved["custom_fact"] == "kept"
    assert started.begin_tools(None).to_dict()["driver"] is None
    assert checkpoint.to_dict() == raw

    resumed = started.with_error_code("rate_limit").resume_interrupted("default")
    assert resumed.phase == "ready"
    assert resumed.error_code is None
    assert started.resume_interrupted("plugin_driver").phase == "request"
