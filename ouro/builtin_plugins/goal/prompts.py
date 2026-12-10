"""Model-facing Goal instructions, status projections, and stop reports."""

from __future__ import annotations

from .state import GoalRecord

GET_GOAL_DESCRIPTION = (
    "Get the current goal's objective, status, report, timestamps, token budget and usage. "
    "Treat missing usage as unknown."
)

CREATE_GOAL_DESCRIPTION = (
    "Create a goal only when the user, system or developer explicitly asks to start one. "
    "Keep the requested scope. Only one unfinished goal is allowed. Continue a matching "
    "active goal."
)

UPDATE_GOAL_DESCRIPTION = (
    "Resume paused or blocked work only when the request and evidence justify it. Wait for "
    "success before continuing. An exhausted budget or unavailable budget usage needs user "
    "action. Mark complete only after verifying all required work. Mark blocked only if the "
    "same obstacle prevents progress for three consecutive goal turns and user input or an "
    "external change is needed. Count one turn per start, resume or automatic continuation. "
    "Tool retries add no turns. Restart the count on resume. After complete or blocked "
    "succeeds, report the status and stop."
)

_ACTIVE_INSTRUCTIONS = """Continue from existing progress within the user's scope and constraints.
An answer ending does not finish the goal: use UpdateGoal when complete or blocked applies.
Use GetGoal when you need the exact objective, report, or current usage."""

_STOPPED_INSTRUCTIONS = """The goal is stopped. Handle the user's current request normally.
Conversation and tool use do not resume goal work. If the current request and evidence justify
resuming a paused or blocked goal, call UpdateGoal with status="active" and wait for success
before continuing goal work."""

_EVENTS = {
    "updated": (
        "The user has changed this goal. Use the updated objective below, keeping relevant "
        "progress and constraints. Start a fresh assessment of obstacles for this objective."
    ),
    "cancelled": (
        "The user has cancelled this goal. There is no current goal. "
        "Handle subsequent user requests normally."
    ),
}


def budget_description(token_budget: int | None) -> str:
    return "No token budget is set." if token_budget is None else f"{token_budget} tokens in total."


def creation_instruction() -> str:
    return (
        "The user has already created a goal with the following objective. "
        "Do not call CreateGoal again."
    )


def goal_context(goal: GoalRecord) -> str:
    """State and next-action guidance; objective and reports are available through GetGoal."""
    lines = [f"Status: {goal.status}"]
    if goal.status == "active":
        lines.extend(
            [f"Token budget: {budget_description(goal.token_budget)}", _ACTIVE_INSTRUCTIONS]
        )
    elif goal.status == "complete":
        lines.append("This goal is complete. Handle the user's current request normally.")
    else:
        if goal.status in {"paused", "budget_exhausted"} and goal.report:
            lines.append(goal.report)
        if goal.status == "budget_exhausted":
            lines.append(
                "The goal is stopped. Handle the user's current request normally. "
                "Only the user can increase or remove the budget before goal work resumes."
            )
        else:
            lines.append(_STOPPED_INSTRUCTIONS)
    return "\n\n".join(lines)


def goal_tool_result(goal: GoalRecord, *, tokens_used: int | None) -> str:
    text = goal_context(goal)
    if goal.status == "complete":
        text += "\n\nBriefly report the achieved result and verification to the user."
    elif goal.status == "blocked":
        text += (
            "\n\nBriefly report to the user the progress made, what prevented completion, "
            "and what is needed to resume."
        )
    if goal.token_budget is not None:
        used = str(tokens_used) if tokens_used is not None else "unavailable"
        text += f"\n\nTotal tokens used: {used}."
    return text


def continuation_prompt(goal: GoalRecord, *, tokens_used: int | None) -> str:
    text = (
        "The goal is still active. Review the latest results and continue from existing progress. "
        "Use UpdateGoal if complete or blocked applies; otherwise take the next useful action."
    )
    if goal.token_budget is not None:
        text += f"\n\n{usage_description(goal.token_budget, tokens_used)}"
    return text


def lifecycle_prompt(action: str, goal: GoalRecord | None) -> str:
    instruction = _EVENTS[action]
    if goal is None or action == "cancelled":
        return instruction
    return f"{instruction}\n\nObjective:\n{goal.objective}"


def usage_description(token_budget: int | None, tokens_used: int | None) -> str:
    used = str(tokens_used) if tokens_used is not None else "unavailable"
    remaining = (
        "not limited by a token budget"
        if token_budget is None
        else str(max(token_budget - tokens_used, 0))
        if tokens_used is not None
        else "unavailable"
    )
    return (
        f"Token budget: {budget_description(token_budget)} "
        f"Tokens used: {used}; tokens remaining: {remaining}."
    )


def format_goal_status(goal: GoalRecord, *, tokens_used: int | None) -> str:
    lines = [
        f"Goal: {goal.status}",
        f"Objective: {goal.objective}",
        usage_description(goal.token_budget, tokens_used),
        f"Created: {goal.created_at}",
        f"Updated: {goal.updated_at}",
    ]
    if goal.report:
        lines.append(f"Report: {goal.report}")
    return "\n".join(lines)


def runtime_stop_report(status: str) -> str:
    cause = {
        "aborted": "Work was interrupted.",
        "failed": "Execution failed before the work could finish.",
        "paused": "Execution stopped before the work could finish.",
        "recoverable": "Execution was interrupted and requires recovery.",
    }[status]
    return f"{cause} Review the issue before resuming goal work."


def budget_stop_report(tokens_used: int, token_budget: int) -> str:
    return (
        f"The goal's token budget was exhausted: {tokens_used} used of {token_budget}. "
        "This does not mean the objective is complete."
    )


USAGE_UNAVAILABLE_REPORT = (
    "Token usage is unavailable, so budgeted goal work has been paused. "
    "Usage reporting must be restored before resuming with a budget; "
    "only the user can remove the budget."
)
NO_TOOL_CALLS_REPORT = (
    "Automatic work ended without a tool call and the goal is still unfinished. "
    "Automatic continuation has been paused to avoid repeating responses. "
    "Review the latest response before deciding whether to resume."
)
