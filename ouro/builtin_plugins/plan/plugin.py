"""Read-only planning mode and review of the exact plan document."""

import re
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from ouro.sdk.plugins import (
    Capabilities,
    Command,
    Data,
    Hook,
    ModeEdit,
    PluginContext,
    PluginRegistration,
    Question,
    Result,
    Session,
    SessionMode,
    Tool,
    ToolCall,
)
from ouro.sdk.plugins.interactions import (
    ReviewAction,
    ReviewOption,
    ReviewRequest,
)

_PLAN_DENY = {"deny": "Plan mode permits read-only tools and edits to the designated plan file."}

ENTER_PLAN_MODE_DESCRIPTION = (
    "Enter read-only planning when the user requests plan review or a design decision "
    "needs agreement before implementation."
)

EXIT_PLAN_MODE_DESCRIPTION = (
    "Submit the current plan file for review. The dialog handles acceptance, revision and "
    "rejection. Options can offer up to three distinct implementation choices."
)

_PLAN_ENDED = "Plan mode ended. Other tool permissions still apply."
_PLAN_INSTRUCTIONS = """Plan mode is active. Deliver an actionable plan in the file below.
Cover the intended outcome, proposed changes, material trade-offs and how to verify success.
Check feasibility against available evidence and address review feedback before resubmitting.

Use read-only tools and write or edit only the designated plan file. Use ExitPlanMode for
review. Implementation requires both an end to plan mode and authorization for the work.

Plan file: {plan_path}"""


def _read_plan(plan_path: str) -> tuple[str, str | None]:
    path = Path(plan_path)
    try:
        plan = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return "", f"No plan file found. Write your plan to {path} first."
    except OSError:
        return "", f"The plan file could not be read: {path}"
    if not plan:
        return "", f"Plan file is empty. Write a non-empty plan to {path} first."
    return plan, None


def register(context: PluginContext) -> PluginRegistration:
    def enter(session: Session) -> Result:
        if session.kind != "primary":
            return Result("Plan mode requires a primary session.", is_error=True)
        if existing := session.modes.get("plan"):
            return Result("Plan mode is active.", existing)
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", session.session_id):
            raise ValueError("invalid session directory")
        path = (
            context.data_dir / "sessions" / session.session_id / "plans" / f"plan_{uuid4().hex}.md"
        )
        state = {"plan_path": str(path.resolve())}
        return Result(
            f"Plan mode activated. Plan file: {path}", state, edits=(ModeEdit("plan", state),)
        )

    async def command(session: Session, argument: str) -> Result:
        action = argument.strip().lower()
        state = session.modes.get("plan", {})
        if action == "off":
            return Result(_PLAN_ENDED, edits=(ModeEdit("plan", None),) if state else (), notice="")
        if action == "status":
            phase = "active" if state else "inactive"
            return Result(
                f"Plan mode phase: {phase}.", {"phase": phase, "plan_path": state.get("plan_path")}
            )
        result = enter(session)
        if result.is_error:
            return result
        notice = "" if action in {"", "on"} else "Send the planning request as a separate message."
        return replace(result, notice=notice)

    async def enter_tool(call: ToolCall) -> Result:
        result = enter(call.session)
        return result if result.is_error else replace(result, notice="Plan mode is active.")

    async def exit_tool(call: ToolCall) -> Result | Question:
        state = call.session.modes.get("plan")
        if not state:
            return Result("Plan mode is inactive.", is_error=True)
        path = state["plan_path"]
        plan, error = _read_plan(path)
        if error:
            return Result(error, is_error=True)
        options = tuple(ReviewOption(**v) for v in call.arguments.get("options", []))
        if call.question is None:
            if len({o.label.strip() for o in options}) != len(options):
                return Result("Provide distinct option labels.", is_error=True)
            request = ReviewRequest(
                "PLAN REVIEW",
                plan,
                (
                    ReviewAction(
                        "accept",
                        "Accept",
                        "Accept the proposal",
                        options,
                        "Choose an implementation approach",
                    ),
                    ReviewAction(
                        "revise",
                        "Revise",
                        "Request changes",
                        feedback=True,
                        prompt="Describe the requested changes, then press Enter",
                    ),
                    ReviewAction("reject", "Reject", "Reject the proposal"),
                ),
                prompt="Choose how to respond to this plan",
            )
            return Question(request.to_json(), "plan")
        request = ReviewRequest.from_json(call.question)
        if request.body != plan:
            return Result(
                "The plan has changed. Submit the current file for review.", is_error=True
            )
        answer = call.answer or {}
        if answer.get("kind") == "unattended":
            chosen = options[0].label if len(options) == 1 else None
            data = {
                "decision": "proceed",
                "resolved_by": "host_policy",
                "resolver_id": answer["resolver_id"],
                "selected_option": chosen,
                "option_selection": "only_option"
                if chosen
                else "agent_discretion"
                if options
                else "not_applicable",
            }
        else:
            try:
                review = request.answer(answer.get("value"))
            except ValueError as exc:
                return Question(replace(request, error=str(exc)).to_json(), "plan")
            if review.action != "accept":
                feedback = review.feedback or ""
                if len(feedback) > 384:
                    feedback = feedback[:384] + "… [feedback truncated]"
                return Result(
                    f"Plan {review.action}: {review.feedback or ''}",
                    {"phase": "active", "action": review.action, "feedback": review.feedback},
                    is_error=True,
                    notice=(
                        f"User requested {review.action}. Plan mode remains active. {feedback}"
                    ),
                )
            data = {"selected_option": review.option}
        decision = (
            "Host policy ended Plan mode unattended."
            if answer.get("kind") == "unattended"
            else "User accepted the plan. Plan mode ended."
        )
        if option := data["selected_option"]:
            decision += (
                f" Selected option: {option}" if len(option) <= 384 else " Option label omitted."
            )
        return Result(
            (
                (
                    "Plan mode ended automatically in unattended mode. Choose an approach from the "
                    "available evidence and proceed within the authorized scope."
                    if answer.get("kind") == "unattended"
                    else "The user accepted the plan. Plan mode ended. Continue within the "
                    "authorized scope."
                )
                + f"\nPlan saved to: {path}\n"
                + (
                    f"Selected option: {data['selected_option']}\n"
                    if data.get("selected_option")
                    else ""
                )
                + plan
            ),
            data | {"phase": "inactive", "plan_path": path, "plan": plan},
            edits=(ModeEdit("plan", None),),
            notice=decision,
        )

    async def prefix(session: Session, event: Data) -> Data:
        return {"prefix": _PLAN_INSTRUCTIONS.format(plan_path=session.modes["plan"]["plan_path"])}

    async def gate(session: Session, event: Data) -> Data | None:
        if event["controls_agents"]:
            return _PLAN_DENY
        if event["effect"] in {"read_only", "control"}:
            return None
        scope = event.get("file_scope")
        if isinstance(scope, dict) and (paths := scope.get("resolved_paths")):
            plan_path = Path(session.modes["plan"]["plan_path"])
            if all(Path(path) == plan_path for path in paths):
                return None
        return _PLAN_DENY

    return PluginRegistration(
        Capabilities(
            tools=(
                Tool(
                    "EnterPlanMode",
                    ENTER_PLAN_MODE_DESCRIPTION,
                    enter_tool,
                    effect="control",
                    exclusive=True,
                    ptc_by_default=False,
                ),
                Tool(
                    "ExitPlanMode",
                    EXIT_PLAN_MODE_DESCRIPTION,
                    exit_tool,
                    parameters={
                        "type": "object",
                        "properties": {
                            "options": {
                                "type": "array",
                                "maxItems": 3,
                                "items": {
                                    "type": "object",
                                    "required": ["label"],
                                    "additionalProperties": False,
                                    "properties": {
                                        "label": {"type": "string", "pattern": r"\S"},
                                        "description": {"type": "string"},
                                    },
                                },
                            }
                        },
                    },
                    effect="control",
                    exclusive=True,
                    ptc_by_default=False,
                    resumable=True,
                    supports_unattended=True,
                ),
            ),
            commands=(
                Command(
                    "plan",
                    "Manage plan mode",
                    command,
                    "[on|off|status]",
                    (
                        ("on", "Enter Plan mode"),
                        ("off", "Leave Plan mode"),
                        ("status", "Show the current phase"),
                    ),
                ),
            ),
        ),
        (
            Hook("before_model_request", prefix, when_mode="plan"),
            Hook("before_tool_call", gate, when_mode="plan", phase="guard"),
        ),
        (SessionMode("plan", "primary_behavior"),),
    )
