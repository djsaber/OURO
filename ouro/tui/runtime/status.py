"""Format window status, context inspection and transcript summaries."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast

from rich.text import Text

from ouro.config.models import AvailableModel
from ouro.kernel.message import MessageRecord
from ouro.kernel.provider_input import provider_message
from ouro.kernel.run import RunRecord

SupervisorRunStatus = Literal[
    "idle",
    "queued",
    "running",
    "cancelling",
    "waiting_user",
    "waiting_approval",
    "waiting_child",
    "completed",
    "aborted",
    "failed",
    "paused",
    "recoverable",
]


RuntimeActivity = Literal[
    "idle",
    "queued",
    "preparing_model",
    "waiting_model",
    "streaming_reasoning",
    "streaming_text",
    "streaming_tool_call",
    "finalizing_response",
    "preparing_tools",
    "waiting_approval",
    "waiting_user",
    "waiting_child",
    "executing_tools",
    "committing_results",
    "compacting",
    "cancelling",
    "completed",
    "aborted",
    "failed",
    "paused",
    "recoverable",
]


def model_display_label(model: AvailableModel) -> str:
    return model.display_name or model.model_id


def run_display_status(run: RunRecord) -> SupervisorRunStatus:
    if run.status == "terminated":
        assert run.termination_reason is not None
        return run.termination_reason
    if run.status == "suspended":
        if run.suspend_reason == "approval":
            return "waiting_approval"
        return "waiting_user" if run.suspend_reason == "user_input" else "waiting_child"
    return run.status


def format_duration(seconds: float) -> str:
    """Format elapsed time with day/hour/minute carries at display precision."""
    seconds = max(0.0, seconds)
    if seconds < 1:
        milliseconds = round(seconds * 1000)
        if milliseconds < 1000:
            return f"{milliseconds}ms"

    minutes, tenths = divmod(round(seconds * 10), 600)
    if minutes == 0:
        return f"{tenths / 10:.1f}s"
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts = []
    if days:
        parts.append(f"{days}d")
    if days or hours:
        parts.append(f"{hours}h")
    parts.extend((f"{minutes}m", f"{tenths / 10:04.1f}s"))
    return " ".join(parts)


@dataclass(frozen=True, slots=True)
class ModelRequestPresentation:
    message_id: str
    model: str
    reasoning_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class RunPresentation:
    run_id: str
    status: SupervisorRunStatus
    model: str
    duration_seconds: float | None
    error: str | None = None
    requests: tuple[ModelRequestPresentation, ...] = ()


def describe_run_pause(run: RunRecord) -> str:
    reason = run.error
    descriptions = {
        "context_blocked": (
            "the conversation could not be prepared for the model. "
            "Try /compact or choose another model with /model"
        ),
        "turn_policy_blocked": (
            "a rule prevented the next step. Check the reported reason before retrying"
        ),
        "model_rounds": "the task reached its limit on model calls",
        "input_tokens": "the task reached its input token limit",
        "output_tokens": "the task reached its output token limit",
        "elapsed_time": "the task reached its time limit",
    }
    detail = (
        descriptions.get(reason, "the task is not ready to continue")
        if isinstance(reason, str)
        else "the task is not ready to continue"
    )
    return f"Still paused: {detail}."


def project_run_presentation(
    run: RunRecord,
    messages: Iterable[MessageRecord] = (),
    *,
    models: Iterable[AvailableModel] = (),
) -> RunPresentation:
    available_models = tuple(models)
    checkpoint: dict[str, Any] = run.checkpoint or {}
    requests = tuple(
        ModelRequestPresentation(
            message_id=message.message_id,
            model=_presented_model_name(
                available_models,
                provider_id=response["provider_id"],
                endpoint_id=response.get("endpoint_id"),
                model_id=response["model_id"],
            ),
            reasoning_seconds=(
                max(
                    0.0,
                    (
                        datetime.fromisoformat(response["reasoning_ended_at"])
                        - datetime.fromisoformat(response["started_at"])
                    ).total_seconds(),
                )
                if response.get("reasoning_ended_at") is not None
                else None
            ),
        )
        for message in messages
        if message.run_id == run.run_id
        and (response := cast(dict[str, Any] | None, message.meta.get("model_response")))
        is not None
        and response.get("model_id")
        and response.get("provider_id")
    )
    model = (
        requests[-1].model
        if requests
        else _presented_model_name(
            available_models,
            endpoint_id=checkpoint.get("endpoint_id"),
            model_id=checkpoint.get("model_id") or checkpoint.get("model_route"),
        )
    )
    duration = (
        max(0.0, (run.updated_at - run.created_at).total_seconds())
        if run.status in {"completed", "terminated"}
        else None
    )
    return RunPresentation(
        run_id=run.run_id,
        status=run_display_status(run),
        model=model,
        duration_seconds=duration,
        error=run.error,
        requests=requests,
    )


def project_run_presentations(
    runs: Iterable[RunRecord],
    messages: Iterable[MessageRecord] = (),
    *,
    models: Iterable[AvailableModel] = (),
) -> tuple[RunPresentation, ...]:
    available_models = tuple(models)
    messages_by_run: dict[str, list[MessageRecord]] = {}
    for message in messages:
        if message.run_id is not None:
            messages_by_run.setdefault(message.run_id, []).append(message)
    return tuple(
        project_run_presentation(
            run,
            messages_by_run.get(run.run_id, ()),
            models=available_models,
        )
        for run in runs
    )


def _presented_model_name(
    models: tuple[AvailableModel, ...],
    *,
    provider_id: str | None = None,
    endpoint_id: str | None = None,
    model_id: str | None = None,
) -> str:
    candidates = models
    if provider_id is not None:
        candidates = tuple(model for model in candidates if model.provider_id == provider_id)
    if endpoint_id is not None:
        candidates = tuple(model for model in candidates if model.endpoint_id == endpoint_id)
    elif model_id is not None:
        candidates = tuple(model for model in candidates if model.model_id == model_id)
    if len(candidates) > 1 and model_id is not None:
        candidates = tuple(model for model in candidates if model.model_id == model_id)
    if len(candidates) == 1:
        model = candidates[0]
        return model_display_label(model)
    return model_id or "unknown model"


def format_context_preview(context: dict[str, Any], response: MessageRecord | None = None) -> Text:
    output = Text()
    output.append("[SYSTEM]", style="ouro.accent")
    output.append("\n" + context["system_prompt"] + "\n\n")
    output.append("[MESSAGES]", style="ouro.accent")
    calls: dict[str, tuple[int, int]] = {}
    for message in context["messages"]:
        _append_message(output, message, calls)
    if response is not None:
        _append_message(output, provider_message(response), calls)
    output.append("\n\n")
    output.append("[TOOLS]", style="ouro.accent")
    for tool in context["tools"]:
        description = " ".join(tool.get("description", "").splitlines())
        output.append(f"\n- {tool['name']}: {description}")
    return output


def _append_message(
    output: Text, message: dict[str, Any], calls: dict[str, tuple[int, int]]
) -> None:
    role = message["role"]
    if role == "tool_result":
        result = message["tool_result"]
        if (result.get("producer") or {}).get("kind", "model") == "model":
            span = calls.pop(result["tool_call_id"], None)
            if span is not None:
                if result.get("is_error"):
                    output.stylize("ouro.failure", *span)
                return
        output.append("\n- Tool: ")
        output.append(
            f"[{result['tool_name']}]", style="ouro.failure" if result.get("is_error") else None
        )
        return
    if role == "assistant":
        calls.clear()
    output.append("\n- ")
    output.append(role.capitalize() + ":", style="ouro.accent" if role == "user" else None)
    output.append(" ")
    parts = []
    for block in message["content"]:
        if block["type"] == "text":
            parts.append(block["text"])
        elif block["type"] == "skill_activation":
            from ouro.serialization.messages import SkillActivationContent

            parts.append(SkillActivationContent(**block).render())
        else:
            parts.append("[image]")
    output.append(" ".join("".join(parts).splitlines()).strip())
    for index, call in enumerate(message.get("tool_calls", ())):
        output.append(" " if index else "\n- Tool: ")
        start = len(output)
        output.append(f"[{call['name']}]")
        calls[call["id"]] = (start, len(output))
