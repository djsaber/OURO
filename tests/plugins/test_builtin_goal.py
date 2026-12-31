from dataclasses import replace

import pytest

from ouro.builtin_plugins.goal import plugin
from ouro.builtin_plugins.goal.arguments import parse_goal_command
from ouro.sdk.plugins import Session, ToolCall


@pytest.mark.parametrize(
    ("argument", "action", "budget", "objective"),
    [
        ("status", "status", None, None),
        ("New goal", "create", None, "New goal"),
        ("--token-budget 30 New goal", "create", 30, "New goal"),
        ("resume --token-budget 25", "resume", 25, None),
        ("resume", "resume", None, None),
        ("replace --token-budget=40 Updated", "replace", 40, "Updated"),
        ("replace Updated", "replace", None, "Updated"),
        ("--token-budgeting analysis", "create", None, "--token-budgeting analysis"),
        (
            "--token-budget 10 --token-budgeting analysis",
            "create",
            10,
            "--token-budgeting analysis",
        ),
    ],
)
def test_goal_command_parser_preserves_optional_budget(
    argument: str,
    action: str,
    budget: int | None,
    objective: str | None,
) -> None:
    parsed = parse_goal_command(argument)

    assert parsed.error is None
    assert parsed.action == action
    assert parsed.token_budget == budget
    assert parsed.objective == objective


@pytest.mark.parametrize(
    "argument",
    [
        "--token-budget 0 Ship",
        "--token-budget -1 Ship",
        "--token-budget many Ship",
        "--token-budget",
        "--no-token-budget=10 Ship",
        "--token-budget 10 --no-token-budget Ship",
        "resume --no-token-budget --token-budget 10",
        "replace --token-budget 10 --token-budget 20 Ship",
        "replace --no-token-budget",
        "cancel Ship",
        "status extra",
    ],
)
def test_invalid_goal_commands_are_rejected(argument):
    assert parse_goal_command(argument).error is not None


def session(used=0):
    return Session(
        "main", "primary", None, {}, "ask", False, None, lambda key: used, {"goal": "live"}
    )


def apply(current, result):
    [edit] = result.edits
    assert edit.mode_id == "goal"
    return replace(current, modes={"goal": edit.state} if edit.state else {})


async def test_command_owns_guidance_objective_and_one_business_identity():
    start = session(4)
    result = await plugin.command(start, "--token-budget 20 Ship")
    assert [item.role for item in result.inputs] == ["harness", "user"]
    assert result.inputs[0].tag == "goal-create" and result.inputs[1].text == "Ship"
    active = apply(start, result)
    identity = result.edits[0].usage_binding
    assert identity
    assert (await plugin.command(active, "Duplicate")).is_error
    pause = await plugin.command(active, "pause")
    paused = apply(active, pause)
    assert pause.edits[0].usage_binding is None
    resume = await plugin.command(paused, "resume")
    resumed = apply(paused, resume)
    assert resume.edits[0].usage_binding == identity
    assert resumed.modes["goal"]["token_budget"] == 20
    updated = await plugin.command(resumed, "replace --no-token-budget Verify")
    assert len(updated.inputs) == 1 and updated.inputs[0].tag == "goal-updated"
    state = apply(resumed, updated)
    assert updated.edits[0].usage_binding == identity
    assert state.modes["goal"]["token_budget"] is None
    assert state.modes["goal"]["objective"] == "Verify"
    assert not apply(state, await plugin.command(state, "cancel")).modes


async def test_model_update_matches_the_request_activation_and_preserves_budget():
    initial = session(5)
    created = await plugin.create_goal(
        ToolCall(initial, {"objective": "Review", "token_budget": 10})
    )
    assert not created.inputs
    active = apply(initial, created)
    call = ToolCall(active, {"status": "blocked", "report": "Needs input"})
    stale = await plugin.update_goal(call)
    assert stale.is_error and stale.data["error"] == "stale_goal_update" and not stale.edits
    stopped = await plugin.update_goal(replace(call, request_activations=("live",)))
    assert stopped.edits[0].exclusive and stopped.edits[0].usage_binding is None
    blocked = apply(active, stopped)
    resume = ToolCall(
        blocked, {"status": "active", "report": "Received input"}, request_activations=("live",)
    )
    result = await plugin.update_goal(resume)
    assert apply(blocked, result).modes["goal"]["token_budget"] == 10
    exhausted = replace(blocked, tokens_used=lambda key: 10)
    assert (await plugin.update_goal(replace(resume, session=exhausted))).is_error
    for action in ("resume", "replace Verify"):
        assert (await plugin.command(exhausted, action)).is_error
    assert not (await plugin.command(exhausted, "resume --token-budget 11")).is_error


@pytest.mark.parametrize(
    "status,usage,automatic,tools,expected",
    [
        ("completed", 10, True, 0, "budget_exhausted"),
        ("completed", None, False, 1, "paused"),
        ("completed", 1, True, 0, "paused"),
        ("terminated", 1, True, 1, "paused"),
        ("completed", 1, False, 0, "continue"),
        ("completed", 1, True, 2, "continue"),
    ],
)
async def test_continuation_accounts_only_for_bound_attempts(
    status, usage, automatic, tools, expected
):
    initial = session(usage)
    current = apply(initial, await plugin.command(initial, "--token-budget 10 Review"))
    event = dict(
        status=status,
        termination_reason="aborted",
        usage_available=usage is not None,
        automatic=automatic,
        tool_count=tools,
        mode_activations=[],
    )
    assert await plugin.finished(current, event) is None
    result = await plugin.finished(current, event | {"mode_activations": ["live"]})
    if expected == "continue":
        assert result["next_input"]["semantic_tag"] == "goal-continue" and "edits" not in result
    else:
        [edit] = result["edits"]
        assert edit["state"]["status"] == expected
        assert edit["state"]["report"] and edit["usage_binding"] is None
