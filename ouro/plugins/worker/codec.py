"""Worker wire-value encoding, decoding and protocol validation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import fields
from typing import Any, Literal

from pydantic import TypeAdapter, ValidationError

from ouro.core.message_semantics import validate_semantic_tag
from ouro.core.session_controls import SessionInputRequest
from ouro.core.system_prompts import SystemPromptFragment
from ouro.plugins.tool_content import decode_worker_content
from ouro.sdk.plugins import v8 as sdk

_TOOL = TypeAdapter(sdk.ToolOutput)
_CONTEXT = TypeAdapter(sdk.ContextOutput)
_SYSTEM_PROMPT = TypeAdapter(SystemPromptFragment)
_COMMAND = TypeAdapter(sdk.CommandOutput)
_SESSION_INPUTS = TypeAdapter(list[SessionInputRequest])
_CONTROLLER = TypeAdapter(sdk.SessionControllerOutput)
_COMPACTION = TypeAdapter(sdk.CompactionOutput)
_CONTINUATION = TypeAdapter(sdk.ContinuationDecision)
_TOOL_POLICY = TypeAdapter(sdk.ToolPolicyDecision)
_PROMPT_POLICY = TypeAdapter(sdk.PromptPolicyDecision)
_TURN_POLICY = TypeAdapter(sdk.TurnPolicyDecision)
_CONTROL_FIELDS = frozenset(field.name for field in fields(sdk.SessionControlTransition))


class WorkerProtocolError(RuntimeError):
    pass


def _object_result(raw: object, method: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise WorkerProtocolError(f"worker {method} result must be an object")
    return raw


def _fields(value: object, *names: str) -> dict[str, object]:
    """Select the fields published by worker protocol v5."""
    return {name: getattr(value, name) for name in names}


def encode_tool(call: sdk.ToolCall | sdk.ToolResumeCall) -> dict[str, object]:
    payload = _fields(call, "tool_call_id", "session_id", "run_id", "tool_name", "workspace")
    payload["arguments"] = dict(call.arguments)
    if isinstance(call, sdk.ToolResumeCall):
        payload.update(request=call.request, resolution=_worker_input_resolution(call.resolution))
    return payload


def _outcome(outcome: sdk.RunOutcome) -> dict[str, object]:
    return {
        **_fields(outcome, "session_id", "run_id", "status", "origin", "final_text", "error"),
        "usage": dict(outcome.usage),
    }


def encode_command(call: sdk.CommandCall) -> dict[str, object]:
    return _fields(call, "command_id", "argument", "session_id", "workspace")


def encode_context(call: sdk.ContextCall) -> dict[str, object]:
    return _fields(call, "session_id", "run_id", "message_count", "model_round", "workspace")


def encode_session_controller(call: sdk.SessionControllerCall) -> dict[str, object]:
    return _fields(
        call,
        "session_id",
        "session_kind",
        "activation_id",
        "controller_id",
        "action",
        "replacement_controller_id",
        "payload",
        "reason",
        "workspace",
    )


def encode_compaction(call: sdk.CompactionCall) -> dict[str, object]:
    return {
        **_fields(call, "session_id", "run_id", "agent_system_prompt", "previous_summary"),
        "messages": [dict(message) for message in call.messages],
    }


def encode_continuation(call: sdk.RunOutcome) -> dict[str, object]:
    return {**_outcome(call), **_fields(call, "tool_call_count", "automatic_continuation")}


def encode_tool_policy(call: sdk.ToolPolicyCall) -> dict[str, object]:
    return {
        **_fields(
            call,
            "session_id",
            "run_id",
            "tool_call_id",
            "tool_name",
            "canonical_tool_id",
            "owner_id",
            "source",
            "effect",
            "batch_behavior",
            "permission_control",
            "workspace",
        ),
        "arguments": dict(call.arguments),
    }


def encode_prompt_policy(call: sdk.PromptPolicyCall) -> dict[str, object]:
    return {
        **_fields(
            call,
            "session_id",
            "prospective_run_id",
            "prompt",
            "input_source",
            "workspace",
            "catalog_id",
        ),
        "attachments": [
            _fields(item, "resource_id", "media_type", "size") for item in call.attachments
        ],
        "skill_activation": _fields(call.skill_activation, "name", "source", "location")
        if call.skill_activation is not None
        else None,
        "execution_contracts": dict(call.execution_contracts),
    }


def encode_turn_policy(call: sdk.TurnCompletionCall) -> dict[str, object]:
    return _fields(call, "session_id", "run_id", "turn_id", "assistant_text", "assistant_reasoning")


def _worker_observation_payload(observation: sdk.Observation) -> dict[str, object]:
    payload: dict[str, object] = {
        "event": observation.event,
        "session_id": observation.session_id,
        "run_id": observation.run_id,
    }
    if isinstance(observation, sdk.RuntimeEventObservation):
        record = observation.record
        payload["record"] = {
            **_fields(
                record, "event_id", "session_id", "run_id", "turn_id", "event_type", "sequence"
            ),
            "created_at": record.created_at.isoformat(),
            "payload": _wire_json(record.payload),
            "metadata": _wire_json(record.metadata),
        }
    elif isinstance(observation, sdk.ContextPreparedObservation):
        payload.update(_fields(observation, "message_count", "tool_count", "model_round"))
        payload["context_metadata"] = _wire_json(observation.context_metadata)
    elif isinstance(
        observation, sdk.ToolCallRequestedObservation | sdk.ToolCallFinishedObservation
    ):
        payload.update(
            tool_call_id=observation.tool_call_id,
            tool_name=observation.tool_name,
            canonical_tool_id=observation.canonical_tool_id,
            owner_id=observation.owner_id,
            effect=observation.effect,
            batch_behavior=observation.batch_behavior,
        )
        if isinstance(observation, sdk.ToolCallRequestedObservation):
            payload["arguments"] = _wire_json(observation.arguments)
        else:
            payload.update(_fields(observation, "is_error", "content", "exit_code"))
            payload["structured"] = _wire_json(observation.structured)
            payload["resource_refs"] = list(observation.resource_refs)
    elif isinstance(observation, sdk.RunFinishedObservation):
        payload["outcome"] = _outcome(observation.outcome)
    else:
        raise WorkerProtocolError(f"unsupported worker observation: {type(observation).__name__}")
    return payload


def _wire_json(value: object) -> object:
    if value is None or isinstance(value, (str, int, float)):
        return value
    if isinstance(value, Mapping):
        return {str(key): _wire_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_wire_json(item) for item in value]
    return value


def _worker_input_resolution(resolution: sdk.ToolInputResolution) -> dict[str, object]:
    if isinstance(resolution, sdk.AnswerResolution):
        return {
            "kind": "answer",
            "value": resolution.value,
            "resolved_by": resolution.resolved_by,
            "resolver_id": resolution.resolver_id,
        }
    if isinstance(resolution, sdk.UnattendedResolution):
        return {
            "kind": "unattended",
            "resolved_by": "host_policy",
            "resolver_id": resolution.resolver_id,
            "reason": resolution.reason,
        }
    raise WorkerProtocolError(f"unsupported tool input resolution: {type(resolution).__name__}")


def _decode_worker_initialization(result: dict[str, Any], method: str) -> dict[str, Any]:
    if not isinstance(result.get("protocol_version"), str):
        raise WorkerProtocolError(f"worker {method} protocol_version must be a string")
    return result


def _decode_worker_contributions(result: dict[str, Any], method: str) -> dict[str, Any]:
    del method
    for kind, values in result.items():
        if isinstance(values, list):
            if any(not isinstance(item, str) for item in values):
                raise WorkerProtocolError(f"worker {kind} contribution ids must be strings")
            continue
        if not isinstance(values, dict) or any(
            not isinstance(identity, str) or not isinstance(descriptor, dict)
            for identity, descriptor in values.items()
        ):
            raise WorkerProtocolError(
                f"worker {kind} contributions must be string ids or descriptor objects"
            )
        if kind == "tools":
            for descriptor in values.values():
                for field in ("parameters_schema", "result_schema"):
                    value = descriptor.get(field, {})
                    if not isinstance(value, dict):
                        raise WorkerProtocolError(f"worker tool {field} must be an object")
    return result


def _decode_worker_tool(
    result: dict[str, Any], method: str
) -> sdk.ToolOutput | sdk.ToolInputRequest:
    if "input_request" in result:
        if {"content", "structured", "resource_refs", "is_error"}.intersection(result):
            raise WorkerProtocolError(
                f"worker {method} cannot return input_request together with tool output"
            )
        return sdk.ToolInputRequest(data=result["input_request"])
    try:
        content = decode_worker_content(result.get("content", ""))
    except ValueError:
        raise WorkerProtocolError(
            f"worker {method} content must be text or typed content parts"
        ) from None
    if not isinstance(result.get("is_error", False), bool):
        raise WorkerProtocolError(f"worker {method} is_error must be a boolean")
    if result.get("session_control_transitions"):
        result = {**result, "session_control_transitions": _worker_control_transitions(result)}
    return _decode(
        _TOOL,
        {
            **result,
            "content": content,
        },
        method,
    )


def _decode_worker_observer(result: dict[str, Any], method: str) -> None:
    if result:
        raise WorkerProtocolError(f"worker {method} result must be empty")


def decode_context(result: dict[str, Any], method: str) -> sdk.ContextOutput:
    output = _decode(_CONTEXT, result, method, extra="forbid")
    for fragment in result.get("fragments", ()):
        if isinstance(fragment, dict):
            if not fragment["text"]:
                raise WorkerProtocolError("worker context fragment text must not be empty")
            if "semantic_tag" in fragment:
                _worker_semantic_tag(fragment["semantic_tag"])
    return output


def _decode_worker_system_prompt(result: dict[str, Any], method: str) -> sdk.SystemPromptFragment:
    part = _decode(_SYSTEM_PROMPT, result, method)
    return sdk.SystemPromptFragment(text=part.text, semantic_tag=part.semantic_tag)


def decode_command(result: dict[str, Any], method: str) -> sdk.CommandOutput:
    if result.get("session_control_transitions"):
        result = {**result, "session_control_transitions": _worker_control_transitions(result)}
    output = _decode(_COMMAND, result, method)
    if output.session_inputs:
        _decode(_SESSION_INPUTS, result["session_inputs"], method, strict=True)
    for batch in result.get("session_input_batches", ()):
        _decode(_SESSION_INPUTS, batch["inputs"], method, strict=True)
    return output


def decode_session_controller(result: dict[str, Any], method: str) -> sdk.SessionControllerOutput:
    return _decode(_CONTROLLER, result, method)


def decode_compaction(result: dict[str, Any], method: str) -> sdk.CompactionOutput:
    usage = result.get("usage", {})
    if not isinstance(usage, dict) or any(
        isinstance(value, bool) or not isinstance(value, (int, float)) for value in usage.values()
    ):
        raise WorkerProtocolError(f"worker {method} usage must be numeric")
    return _decode(_COMPACTION, result, method)


def decode_continuation(result: dict[str, Any], method: str) -> sdk.ContinuationDecision:
    if result.get("session_control_transitions"):
        result = {**result, "session_control_transitions": _worker_control_transitions(result)}
    decision = _decode(_CONTINUATION, result, method)
    _worker_semantic_tag(decision.semantic_tag)
    return decision


def decode_tool_policy(result: dict[str, Any], method: str) -> sdk.ToolPolicyDecision:
    return _decode(_TOOL_POLICY, result, method)


def decode_prompt_policy(result: dict[str, Any], method: str) -> sdk.PromptPolicyDecision:
    return _decode(_PROMPT_POLICY, result, method)


def decode_turn_policy(result: dict[str, Any], method: str) -> sdk.TurnPolicyDecision:
    return _decode(_TURN_POLICY, result, method)


def _decode[T](
    adapter: TypeAdapter[T],
    raw: object,
    method: str,
    *,
    strict: bool | None = None,
    extra: Literal["forbid"] | None = None,
) -> T:
    try:
        return adapter.validator.validate_python(raw, strict=strict, extra=extra)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(map(str, error['loc']))}: {error['msg']}"
            for error in exc.errors(include_input=False, include_url=False)
        )
        raise WorkerProtocolError(f"worker {method}: {details}") from None


def _worker_control_transitions(result: dict[str, Any]) -> tuple[sdk.SessionControlTransition, ...]:
    """Construct SDK intents without rewalking transport-owned JSON payloads.

    The shared SDK-to-core boundary owns control semantics and payload validation.
    """
    values = result["session_control_transitions"]
    if not isinstance(values, list):
        raise WorkerProtocolError("worker session_control_transitions must be a list")
    transitions = []
    for value in values:
        if not isinstance(value, dict):
            raise WorkerProtocolError("worker session control transition must be an object")
        fields = {key: item for key, item in value.items() if key in _CONTROL_FIELDS}
        try:
            if "replace_activation_ids" in fields:
                fields["replace_activation_ids"] = tuple(fields["replace_activation_ids"])
            transitions.append(sdk.SessionControlTransition(**fields))
        except (TypeError, ValueError) as exc:
            raise WorkerProtocolError(
                f"worker session control transition is invalid: {exc}"
            ) from exc
    return tuple(transitions)


def _worker_semantic_tag(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise WorkerProtocolError("worker message semantic_tag must not be empty")
    try:
        return validate_semantic_tag(value)
    except ValueError as exc:
        raise WorkerProtocolError(f"worker message semantic_tag is invalid: {exc}") from exc
