"""Session goal lifecycle, model tools, context and continuation policy."""

from dataclasses import asdict, replace
from uuid import uuid4

from ouro.sdk.plugins import (
    Capabilities,
    Command,
    Data,
    Hook,
    Input,
    ModeEdit,
    PluginContext,
    PluginRegistration,
    Result,
    Session,
    SessionMode,
    Tool,
    ToolCall,
)

from . import prompts
from .arguments import parse_goal_command
from .record import GoalRecord, utc_now


def current(session: Session) -> GoalRecord | None:
    state = session.modes.get("goal")
    return GoalRecord.from_json(state) if state else None


def edit(goal: GoalRecord, *, rotate: bool = False, context_delivered: bool = False) -> ModeEdit:
    return ModeEdit(
        "goal",
        asdict(goal),
        usage_binding=goal.goal_id if goal.status == "active" else None,
        exclusive=goal.status != "complete",
        rotate=rotate,
        context_delivered=context_delivered,
    )


def report(
    session: Session,
    goal: GoalRecord,
    *edits: ModeEdit,
    inputs: tuple[Input, ...] = (),
    action=None,
    input_action=None,
) -> Result:
    used = session.tokens_used(goal.goal_id)
    return Result(
        prompts.format_goal_status(goal, tokens_used=used),
        {"goal": goal.to_public(tokens_used=used)},
        edits=edits,
        inputs=inputs,
        run_action=action,
        input_action=input_action,
    )


def create(session: Session, objective: str, budget: int | None, *, command: bool) -> Result:
    goal = current(session)
    if session.kind != "primary" or goal and goal.status != "complete":
        return Result(
            "A goal requires a primary session without an unfinished goal.", is_error=True
        )
    if not objective.strip() or budget is not None and (type(budget) is not int or budget < 1):
        return Result("A goal requires an objective and a positive optional budget.", is_error=True)
    stamp = utc_now()
    goal = GoalRecord(uuid4().hex, objective, "active", budget, stamp, stamp, None)
    inputs = (
        (Input(prompts.creation_instruction(), tag="goal-create"), Input(objective, "user"))
        if command
        else ()
    )
    output = report(
        session,
        goal,
        edit(goal, rotate=True, context_delivered=not command),
        inputs=inputs,
        input_action="cancel" if command else None,
    )
    return (
        output
        if command
        else replace(
            output,
            content=prompts.goal_tool_result(goal, tokens_used=0),
            notice="Goal created and active.",
        )
    )


async def command(session: Session, argument: str) -> Result:
    parsed = parse_goal_command(argument)
    if parsed.error:
        return Result(parsed.error, is_error=True)
    if parsed.action == "create":
        return create(session, parsed.objective or "", parsed.token_budget, command=True)
    goal = current(session)
    if goal is None:
        return Result("No goal is set.", {"goal": None}, is_error=parsed.action != "status")
    if parsed.action == "status":
        return report(session, goal)
    if parsed.action == "cancel":
        return Result(
            "Goal cancelled.",
            {"goal": None},
            edits=(ModeEdit("goal", None),),
            input_action="cancel",
        )
    if parsed.action == "pause":
        if goal.status != "active":
            return Result("Only an active goal can be paused.", is_error=True)
        stopped = replace(goal, status="paused", updated_at=utc_now())
        return report(
            session, stopped, edit(stopped, rotate=True), action="stop", input_action="hold"
        )
    if (
        parsed.action == "resume"
        and goal.status not in {"paused", "blocked", "budget_exhausted"}
        or goal.status == "complete"
    ):
        return Result("The goal cannot be resumed or replaced in its current state.", is_error=True)
    budget = None if parsed.clear_budget else (parsed.token_budget or goal.token_budget)
    used = session.tokens_used(goal.goal_id)
    if budget is not None and (used is None or budget <= used):
        return Result("Set a total budget above the recorded usage.", is_error=True)
    updated = replace(
        goal,
        objective=parsed.objective or goal.objective,
        token_budget=budget,
        status="active",
        report=None,
        updated_at=utc_now(),
    )
    inputs = (
        (Input(prompts.lifecycle_prompt("updated", updated), tag="goal-updated"),)
        if parsed.action == "replace"
        else ()
    )
    return report(
        session,
        updated,
        edit(updated, rotate=True),
        inputs=inputs,
        action="continue",
        input_action="cancel" if inputs else "resume",
    )


async def get_goal(call: ToolCall) -> Result:
    goal = current(call.session)
    return report(call.session, goal) if goal else Result("goal_not_found", is_error=True)


async def create_goal(call: ToolCall) -> Result:
    return create(
        call.session, call.arguments["objective"], call.arguments.get("token_budget"), command=False
    )


async def update_goal(call: ToolCall) -> Result:
    goal = current(call.session)
    status, evidence = call.arguments["status"], call.arguments["report"]
    if goal and call.session.activations["goal"] not in call.request_activations:
        return Result(
            "The goal changed after this request.", {"error": "stale_goal_update"}, is_error=True
        )
    if (
        not goal
        or not evidence.strip()
        or not (
            goal.status == "active"
            and status in {"complete", "blocked"}
            or goal.status in {"paused", "blocked"}
            and status == "active"
        )
    ):
        return Result(
            "The requested transition requires a valid goal state and report.", is_error=True
        )
    if (
        status == "active"
        and goal.token_budget is not None
        and ((used := call.session.tokens_used(goal.goal_id)) is None or used >= goal.token_budget)
    ):
        return Result("The goal budget is exhausted.", is_error=True)
    updated = replace(
        goal, status=status, report=None if status == "active" else evidence, updated_at=utc_now()
    )
    output = report(call.session, updated, edit(updated, rotate=True, context_delivered=True))
    return replace(
        output,
        notice=f"Goal status is now {updated.status}.",
        content=prompts.goal_tool_result(
            updated, tokens_used=call.session.tokens_used(updated.goal_id)
        ),
    )


async def context(session: Session, event: Data) -> Data | None:
    goal = current(session)
    if goal:
        return {"context": prompts.goal_context(goal), "semantic_tag": "goal-context"}
    return None


async def finished(session: Session, event: Data) -> Data | None:
    goal = current(session)
    if (
        not goal
        or goal.status != "active"
        or session.activations["goal"] not in event["mode_activations"]
    ):
        return None
    used = session.tokens_used(goal.goal_id)
    if event["status"] != "completed":
        reason = prompts.runtime_stop_report(event["termination_reason"])
    elif goal.token_budget is not None and (not event["usage_available"] or used is None):
        reason = prompts.USAGE_UNAVAILABLE_REPORT
    elif goal.token_budget is not None and used is not None and used >= goal.token_budget:
        stopped = replace(
            goal,
            status="budget_exhausted",
            report=prompts.budget_stop_report(used, goal.token_budget),
            updated_at=utc_now(),
        )
        return {"edits": [asdict(edit(stopped))]}
    elif event["automatic"] and event["tool_count"] == 0:
        reason = prompts.NO_TOOL_CALLS_REPORT
    else:
        return {
            "next_input": {
                "text": prompts.continuation_prompt(goal, tokens_used=used),
                "semantic_tag": "goal-continue",
            }
        }
    return {
        "edits": [asdict(edit(replace(goal, status="paused", report=reason, updated_at=utc_now())))]
    }


def register(context_: PluginContext) -> PluginRegistration:
    return PluginRegistration(
        Capabilities(
            tools=(
                Tool("GetGoal", prompts.GET_GOAL_DESCRIPTION, get_goal, effect="control"),
                Tool(
                    "CreateGoal",
                    prompts.CREATE_GOAL_DESCRIPTION,
                    create_goal,
                    parameters={
                        "type": "object",
                        "properties": {
                            "objective": {"type": "string", "minLength": 1},
                            "token_budget": {"type": "integer", "minimum": 1},
                        },
                        "required": ["objective"],
                    },
                    effect="control",
                    exclusive=True,
                    ptc_by_default=False,
                ),
                Tool(
                    "UpdateGoal",
                    prompts.UPDATE_GOAL_DESCRIPTION,
                    update_goal,
                    parameters={
                        "type": "object",
                        "properties": {
                            "status": {"enum": ["active", "complete", "blocked"]},
                            "report": {
                                "type": "string",
                                "minLength": 1,
                                "description": (
                                    "For complete, give the results and verification evidence. "
                                    "For blocked, state progress, the obstacle and what would "
                                    "unblock it. For active, explain what enables resumption."
                                ),
                            },
                        },
                        "required": ["status", "report"],
                    },
                    effect="control",
                    exclusive=True,
                    ptc_by_default=False,
                ),
            ),
            commands=(
                Command(
                    "goal",
                    "Manage the session goal",
                    command,
                    "[--token-budget N | --no-token-budget] <objective> | status | pause | "
                    "resume | cancel | replace <objective>",
                    (
                        ("status", "Show the latest goal"),
                        ("pause", "Pause the active goal"),
                        ("resume", "Resume the latest goal"),
                        ("cancel", "Cancel the latest goal"),
                        ("replace", "Replace the goal objective"),
                    ),
                ),
            ),
        ),
        (
            Hook("before_model_request", context, when_mode="goal"),
            Hook("on_run_finished", finished, when_mode="goal"),
        ),
        (
            SessionMode(
                "goal",
                "primary_behavior",
                projection_tags=(
                    "goal-context",
                    "goal-create",
                    "goal-continue",
                    "goal-updated",
                ),
            ),
        ),
    )
