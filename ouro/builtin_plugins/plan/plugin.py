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
    PlanConfirmationAnswer,
    PlanConfirmationRequest,
    PlanOption,
)

_PLAN_WRITERS = {
    "ouro.host/tools/Write",
    "ouro.host/tools/Edit",
}

ENTER_PLAN_MODE_DESCRIPTION = (
    "Enter plan mode when scope or design needs agreement before implementation. Use read-only "
    "tools and write only the designated plan file. Skip small, well-specified edits."
)

EXIT_PLAN_MODE_DESCRIPTION = (
    "Submit the completed plan file for review. Use AskUser for missing requirements. Begin "
    "implementation only after the plan is accepted."
)

_PLAN_ENDED = "Plan mode ended. Other tool permissions still apply."
_PLAN_INSTRUCTIONS = """Plan mode is active. Investigate with read-only tools. Use Write or Edit
only for the exact plan file below; no other file may be changed. Shell commands and other tools
that can make changes, or whose effects are unspecified, are unavailable in this mode.
Tool approval does not override these restrictions.

1. Read the relevant files and clarify missing requirements with AskUser when needed.
2. Develop a concrete recommendation, check key assumptions, and identify trade-offs.
3. Write an actionable implementation plan and verification steps to the plan file.
4. Call ExitPlanMode for review. Begin implementation only after it confirms plan mode has ended.

If the plan offers distinct implementation alternatives, pass up to three as ExitPlanMode options.
Acceptance, revision, and rejection are already provided by the review dialog; do not make them
options or ask for plan approval through ordinary text or AskUser. Questions about requirements
must be self-contained rather than assuming the user has read the plan file.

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
            return Result(
                _PLAN_ENDED, edits=(ModeEdit("plan", None),) if state else (), command_notice=""
            )
        if action == "status":
            phase = "active" if state else "inactive"
            return Result(
                f"Plan mode phase: {phase}.", {"phase": phase, "plan_path": state.get("plan_path")}
            )
        result = enter(session)
        if result.is_error:
            return result
        notice = "" if action in {"", "on"} else "Send the planning request as a separate message."
        return replace(result, command_notice=notice)

    async def enter_tool(call: ToolCall) -> Result:
        result = enter(call.session)
        return (
            result if result.is_error else replace(result, decision_summary="Plan mode is active.")
        )

    async def exit_tool(call: ToolCall) -> Result | Question:
        state = call.session.modes.get("plan")
        if not state:
            return Result("Plan mode is inactive.", is_error=True)
        path = state["plan_path"]
        plan, error = _read_plan(path)
        if error:
            return Result(error, is_error=True)
        if call.question is None:
            options = tuple(PlanOption.from_json(v) for v in call.arguments.get("options", []))
            return Question(PlanConfirmationRequest(path, plan, options).to_json(), "plan")
        request = PlanConfirmationRequest.from_json(call.question)
        if (request.plan_path, request.plan) != (path, plan):
            return Result(
                "The plan has changed. Submit the current file for review.", is_error=True
            )
        answer = call.answer or {}
        if answer.get("kind") == "unattended":
            chosen = request.options[0].label if len(request.options) == 1 else None
            data = {
                "decision": "proceed",
                "resolved_by": "host_policy",
                "resolver_id": answer["resolver_id"],
                "selected_option": chosen,
                "option_selection": "only_option"
                if chosen
                else "agent_discretion"
                if request.options
                else "not_applicable",
            }
        else:
            try:
                review = PlanConfirmationAnswer.from_json(answer.get("value", answer))
            except ValueError as exc:
                return Question(replace(request, error=str(exc)).to_json(), "plan")
            if (
                review.action == "accept"
                and request.options
                and review.option not in {o.label for o in request.options}
            ):
                return Question(
                    replace(request, error="Select a proposed plan option.").to_json(), "plan"
                )
            if review.action != "accept":
                feedback = review.feedback or ""
                if len(feedback) > 384:
                    feedback = feedback[:384] + "… [feedback truncated]"
                return Result(
                    f"Plan {review.action}: {review.feedback or ''}",
                    {"phase": "active", "action": review.action, "feedback": review.feedback},
                    is_error=True,
                    decision_summary=(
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
                    else "The user accepted the plan. Proceed with implementation."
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
            decision_summary=decision,
        )

    async def prefix(session: Session, event: Data) -> Data:
        return {"prefix": _PLAN_INSTRUCTIONS.format(plan_path=session.modes["plan"]["plan_path"])}

    async def gate(session: Session, event: Data) -> Data | None:
        if (
            event["identity"] in {"plan:EnterPlanMode", "plan:ExitPlanMode"}
            or event["effect"] == "read_only"
        ):
            return None
        raw = event["arguments"].get("path")
        if event["identity"] in _PLAN_WRITERS and isinstance(raw, str):
            target = Path(session.workspace or ".") / Path(raw).expanduser()
            if target.resolve() == Path(session.modes["plan"]["plan_path"]).resolve():
                return None
        return {"deny": "Plan mode permits read-only tools and edits to the designated plan file."}

    return PluginRegistration(
        Capabilities(
            tools=(
                Tool(
                    "EnterPlanMode",
                    ENTER_PLAN_MODE_DESCRIPTION,
                    enter_tool,
                    effect="state_changing",
                    exclusive=True,
                    ptc_by_default=False,
                ),
                Tool(
                    "ExitPlanMode",
                    EXIT_PLAN_MODE_DESCRIPTION,
                    exit_tool,
                    {"type": "object", "properties": {"options": {"type": "array", "maxItems": 3}}},
                    effect="state_changing",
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
            Hook("before_tool_call", gate, when_mode="plan"),
        ),
        (SessionMode("plan", "primary_behavior", projection_tags=("plan-context",)),),
    )
