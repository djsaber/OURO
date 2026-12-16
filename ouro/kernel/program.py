"""PTC admission, ordered replay and the two JSON boundaries of a program."""

import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import cast

from .errors import ConflictError
from .message import ResourceRef
from .ports.tools import ProgramLimits, ToolRequest
from .submission import Submission, interrupted_call
from .tool import ToolBatchView, ToolCallRecord, ToolDefinition, ToolOutcomeRecord, same_json
from .values import Json, JsonObject, new_id

RUN_CODE_TOOL_NAME = "RunCode"
CONTRACT = "ptc/v2"
LIMITS = ProgramLimits()
SOURCE_BYTES = 16 * 1024
STEP_BYTES = 256 * 1024
EXCHANGE_BYTES = 2 * 1024**2
FINAL_BYTES = 64 * 1024
MAX_RESOURCES = 16
MEDIA_BYTES = 20 * 1024**2


class ProgramError(ValueError):
    """A bounded host diagnostic suitable for the parent receipt."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code

    def checkpoint(self) -> JsonObject:
        return {"code": self.code, "message": str(self)[:900]}


def needs_replay(call: ToolCallRecord, event: JsonObject | None) -> bool:
    """Only a known result or a matching continuation needs the program again."""
    if call.status == "waiting_approval":
        return event is not None and event.get("approved") is True
    if call.status in {"waiting_child", "waiting_user"}:
        return event is not None
    return call.status == "completed"


def program_checkpoint(
    plan: Submission, offered: Mapping[str, ToolDefinition], activations: tuple[str, ...]
) -> JsonObject:
    """Freeze the private directory with the accepted response, never in its message."""
    parent = _single_parent(plan)
    if RUN_CODE_TOOL_NAME in offered:
        raise ConflictError("RunCode conflicts with a registered tool")
    progress = ProgramProgress(
        parent,
        {name: d.binding for name, d in offered.items()},
        activations,
    )
    return plan.checkpoint() | {"program": progress.checkpoint()}


def _single_parent(plan: Submission) -> ToolCallRecord:
    if (
        plan.producer != "model"
        or len(plan.calls) != 1
        or plan.calls[0].tool_name != RUN_CODE_TOOL_NAME
        or plan.calls[0].status != "ready"
        or not plan.calls[0].binding
    ):
        raise ConflictError("RunCode requires a single admitted model request")
    return plan.calls[0].with_host(program_parent=True)


def program_source(parent: ToolCallRecord) -> str:
    code = parent.arguments.get("code")
    if set(parent.arguments) != {"code"} or not isinstance(code, str) or not code.strip():
        raise ProgramError("invalid_code", "RunCode requires a nonempty code string.")
    try:
        if len(code.encode()) <= SOURCE_BYTES:
            return code
    except UnicodeError:
        pass
    raise ProgramError(
        "invalid_code", f"Source must be valid UTF-8 within {SOURCE_BYTES // 1024} KiB."
    )


def settled_prefix(
    history: ToolBatchView, count: int
) -> tuple[tuple[ToolCallRecord, ToolOutcomeRecord], ...]:
    observations = {o.key: o for o in history.outcomes}
    prefix = []
    for step, call in enumerate(history.latest[:count], 1):
        if (
            call.host.get("step") != step
            or call.status != "completed"
            or call.key not in observations
            or (step < count and call.host.get("exclusive"))
        ):
            raise ProgramError("invalid_history", f"Cannot reconstruct settled step {step}.")
        prefix.append((call, observations[call.key]))
    if len(prefix) != count:
        raise ProgramError("invalid_history", "Missing settled program steps.")
    return tuple(prefix)


def match_request(step: int, event: object, call: ToolCallRecord) -> None:
    original = call.host.get("original_arguments", call.arguments)
    if (
        not isinstance(event, ToolRequest)
        or call.host.get("step") != step
        or event.name != call.tool_name
        or not same_json(event.arguments, original)
    ):
        raise ProgramError("trace_changed", f"Program request diverged at step {step}.")


@dataclass(frozen=True, slots=True)
class ProgramProgress:
    """The admitted parent and durable state between interpreter events."""

    parent: ToolCallRecord
    bindings: JsonObject
    activations: tuple[str, ...]
    contract: str = CONTRACT
    settled_step: int = 0
    exchange_bytes: int = 0
    decision: str | None = None
    stop: ProgramError | None = None

    @classmethod
    def restore(cls, plan: Submission, facts: JsonObject) -> ProgramProgress:
        parent = _single_parent(plan)
        data = cast(JsonObject, facts["program"])
        if parent.tool_call_id != data["parent_call_id"]:
            raise ConflictError("program checkpoint belongs to another request")
        count, used = data["settled_step"], data["exchange_bytes"]
        if (
            not isinstance(data["contract"], str)
            or not data["contract"]
            or type(count) is not int
            or not 0 <= count <= LIMITS.steps
            or type(used) is not int
            or not 0 <= used <= EXCHANGE_BYTES
        ):
            raise ValueError("invalid program checkpoint")
        modes = data["mode_activations"]
        if not isinstance(modes, list) or not all(isinstance(a, str) for a in modes):
            raise ValueError("invalid program mode activations")
        bindings = data["bindings"]
        if not isinstance(bindings, dict) or RUN_CODE_TOOL_NAME in bindings or not all(bindings):
            raise ValueError("invalid program bindings")
        decision = data.get("decision")
        if decision is not None and (not isinstance(decision, str) or not 0 < len(decision) <= 768):
            raise ValueError("invalid committed decision")
        stop = data.get("stop")
        if stop is not None and (
            not isinstance(stop, dict)
            or not all(
                isinstance(value := stop[k], str) and 0 < len(value) <= 900
                for k in ("code", "message")
            )
        ):
            raise ValueError("invalid stopped program")

        return cls(
            parent,
            bindings,
            tuple(cast(list[str], modes)),
            data["contract"],
            count,
            used,
            decision,
            ProgramError(str(stop["code"]), str(stop["message"])) if stop else None,
        )

    def checkpoint(self) -> JsonObject:
        data: JsonObject = {
            "parent_call_id": self.parent.tool_call_id,
            "bindings": self.bindings,
            "contract": self.contract,
            "settled_step": self.settled_step,
            "exchange_bytes": self.exchange_bytes,
            "mode_activations": list(self.activations),
        }
        if self.decision:
            data["decision"] = self.decision
        if self.stop:
            data["stop"] = self.stop.checkpoint()
        return data

    def check_step(self, call: ToolCallRecord, step: int) -> None:
        host = call.host
        if (
            call.batch_id == self.parent.batch_id
            or call.seq != step - 1
            or call.attempt != 1
            or host.get("submission_id") != self.parent.host["submission_id"]
            or host.get("parent_call_id") != self.parent.tool_call_id
            or type(host.get("step")) is not int
            or host["step"] != step
            or type(host.get("exclusive")) is not bool
            or "program_parent" in host
            or not isinstance(host.get("original_arguments", call.arguments), dict)
            or not isinstance(call.arguments, dict)
            or call.tool_name not in self.bindings
            or call.binding != self.bindings[call.tool_name]
        ):
            raise ValueError("invalid program step")

    def validate_history(
        self, facts: JsonObject, calls: list[ToolCallRecord], active: str | None
    ) -> None:
        """Check imported history without replaying the program or projecting resources."""
        count = self.settled_step
        if (
            facts["next_index"] != 0
            or facts["phase"] not in {"model_tools", "tools"}
            or len(calls) > LIMITS.steps
            or len({c.batch_id for c in calls}) != len(calls)
        ):
            raise ValueError("invalid program checkpoint")
        # The budget can pause an admitted parent before its first source check.
        if calls or self.stop:
            program_source(self.parent)
            if facts["phase"] == "model_tools":
                raise ValueError("program started before dispatch")
        if self.stop:
            if active or len(calls) not in {count, count + 1}:
                raise ValueError("invalid stopped program")
        elif len(calls) != count + int(bool(active)) or bool(count) != bool(self.exchange_bytes):
            raise ValueError("invalid program progress")

        for step, call in enumerate(calls, 1):
            self.check_step(call, step)
            if step <= count and call.status != "completed":
                raise ValueError("unsettled program prefix")
            if step < len(calls) and call.host["exclusive"]:
                raise ValueError("step after exclusive call")
        if bool(self.decision) != bool(count and calls[count - 1].host["exclusive"]):
            raise ValueError("decision does not match settled prefix")
        if len(calls) > count:
            current = calls[count]
            if active and (
                current.batch_id != active
                or (current.interaction or {}).get("mode_activations") != list(self.activations)
            ):
                raise ValueError("wrong active program step")
            if (self.stop or facts.get("settling_batch_id")) and current.status not in {
                "completed",
                "aborted",
                "failed",
                "unknown_outcome",
            }:
                raise ValueError("unfinished program step")

    def source(self) -> str:
        if self.contract != CONTRACT:
            raise ProgramError("incompatible_contract", "Program execution contract changed.")
        return program_source(self.parent)

    def new_step(self, request: ToolRequest, definition: ToolDefinition | None) -> ToolCallRecord:
        name = request.name
        if name not in self.bindings or name == RUN_CODE_TOOL_NAME:
            raise ProgramError("not_admitted", "Requested tool was not offered to this program.")
        number = self.settled_step + 1
        return ToolCallRecord(
            new_id("batch"),
            new_id("call"),
            number - 1,
            name,
            request.arguments,
            interaction={
                "binding": self.bindings[name],
                "mode_activations": list(self.activations),
            },
        ).with_host(
            submission_id=self.parent.host["submission_id"],
            parent_call_id=self.parent.tool_call_id,
            step=number,
            exclusive=definition is not None and definition.batch_behavior == "exclusive",
        )

    def settle(
        self,
        call: ToolCallRecord,
        outcome: ToolOutcomeRecord,
        activations: tuple[str, ...],
        *,
        interrupted: bool,
    ) -> ProgramProgress:
        """Record committed effects before projecting the result, which can still fail."""
        step = f"Step {call.host['step']} ({call.tool_name[:100]})"
        if interrupted:
            raise ProgramError(
                "settlement_interrupted",
                f"{step}. Settlement interrupted. Session changes not applied. "
                "External hook effects unknown.",
            )
        if call.status != "completed":
            reason = str(call.host.get("error_code", call.status))
            detail = (
                "Outcome unknown. Verify before repeating."
                if call.status == "unknown_outcome"
                else "No further tools executed."
            )
            raise ProgramError(reason, f"{step} stopped ({reason}). {detail}")
        return replace(
            self,
            settled_step=self.settled_step + 1,
            activations=activations,
            decision=committed_decision(call, outcome) if call.host.get("exclusive") else None,
        )

    def stopped_parent(self, error: ProgramError) -> ToolCallRecord:
        return self.parent.failure(error.code, self.diagnostic("stopped", str(error)))

    def diagnostic(self, action: str, reason: str) -> str:
        effects = self.decision or ("Committed effects remain." if self.settled_step else "")
        text = f"Program {action} after {self.settled_step} settled steps."
        return " ".join(filter(None, (text, effects, reason)))[:1024]


def committed_decision(call: ToolCallRecord, result: ToolOutcomeRecord) -> str:
    """Only an explicit public notice may add business detail to a host diagnostic."""
    state = "a business error" if result.is_error else "success"
    text = f"Exclusive step {call.host['step']} ({call.tool_name[:100]}) committed with {state}."
    summary = call.host.get("decision_summary")
    if isinstance(summary, str) and summary.strip():
        return f"{text} {summary}"
    if not result.is_error and result.control:
        edits = result.control.get("edits")
        if isinstance(edits, list) and edits:
            return f"{text} Session mode changes applied: {len(edits)}."
    return text


def exclusive_violation() -> ProgramError:
    return ProgramError(
        "exclusive_conflict", "The next request was not executed. Make a new decision."
    )


def _json_tree(value: object) -> bool:
    if type(value) is dict:
        return all(type(k) is str and _json_tree(v) for k, v in value.items())
    if type(value) is list:
        return all(_json_tree(v) for v in value)
    return value is None or type(value) in (int, float, bool, str)


def encode(value: object, *, untrusted: bool = False) -> bytes:
    try:
        if untrusted and not _json_tree(value):
            raise ValueError
        return json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode()
    except TypeError, ValueError, RecursionError, OverflowError:
        raise ProgramError("invalid_json", "Expected finite UTF-8 JSON data.") from None


def request_bytes(request: ToolRequest) -> int:
    if type(request.name) is not str or not request.name or type(request.arguments) is not dict:
        raise ProgramError("invalid_request", "Expected call(name, arguments).")
    return len(encode([request.name, request.arguments], untrusted=True))


def charge(total: int, size: int) -> int:
    if size > STEP_BYTES:
        raise ProgramError("step_limit", f"Step exchange exceeds {STEP_BYTES // 1024} KiB.")
    if total + size > EXCHANGE_BYTES:
        raise ProgramError(
            "exchange_limit", f"Program exchange exceeds {EXCHANGE_BYTES // 1024**2} MiB."
        )
    return total + size


@dataclass(frozen=True, slots=True)
class DeliveredResource:
    resource: ResourceRef
    block: JsonObject | None


def project(
    step: int,
    outcome: ToolOutcomeRecord,
    owned: Mapping[str, ResourceRef],
    delivered: dict[str, DeliveredResource],
) -> JsonObject:
    result = outcome.result
    body = result.get("content", "")
    media: dict[str, JsonObject] = {}
    if isinstance(body, list):
        texts = []
        for block in body:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                texts.append(str(block.get("text", "")))
            elif block.get("type") in ("image", "audio", "video") and isinstance(
                rid := block.get("resource_id"), str
            ):
                media[rid] = {
                    k: block[k]
                    for k in ("type", "resource_id", "media_type", "uri_prefix")
                    if k in block
                }
        body = "".join(texts)
    if not isinstance(body, str):
        raise ProgramError("invalid_result", f"Invalid text content at step {step}.")
    resources: list[Json] = []
    for index, rid in enumerate(outcome.resource_ids, 1):
        if rid not in owned:
            raise ProgramError("missing_resource", f"Step {step} has an unavailable resource.")
        ref = f"{step}/{index}"
        resource, part = owned[rid], media.get(rid)
        delivered[ref] = DeliveredResource(resource, part)
        resources.append(
            {
                "ref": ref,
                "type": part["type"] if part else "file",
                "media_type": resource.media_type,
            }
        )
    metadata = result.get("metadata")
    return {
        "content": body,
        "structured": result.get("structured", {}),
        "is_error": outcome.is_error,
        "resources": resources,
        "output_truncated": isinstance(metadata, dict) and metadata.get("output_truncated") is True,
    }


def final_result(value: object, delivered: Mapping[str, DeliveredResource]) -> JsonObject:
    if type(value) is not dict or "value" not in value or value.keys() - {"value", "resources"}:
        raise ProgramError("invalid_return", "Return value and optional resources only.")
    if len(encode(value, untrusted=True)) > FINAL_BYTES:
        raise ProgramError(
            "delivery_limit",
            f"Final JSON exceeds {FINAL_BYTES // 1024} KiB. Return a smaller value.",
        )
    refs = value.get("resources", [])
    if not isinstance(refs, list):
        raise ProgramError("invalid_resource", "Expected a list of resource references.")
    selected: dict[str, DeliveredResource] = {}
    for ref in refs:
        if not isinstance(ref, str) or ref not in delivered:
            raise ProgramError("invalid_resource", "Resource was not delivered to this program.")
        item = delivered[ref]
        selected.setdefault(item.resource.resource_id, item)
    if (
        len(selected) > MAX_RESOURCES
        or sum(i.resource.size for i in selected.values()) > MEDIA_BYTES
    ):
        raise ProgramError(
            "delivery_limit",
            f"Return at most {MAX_RESOURCES} resources and {MEDIA_BYTES // 1024**2} MiB of media.",
        )
    text = encode(value["value"]).decode()
    parts: list[Json] = [{"type": "text", "text": text}]
    parts.extend(item.block for item in selected.values() if item.block)
    return {"content": parts if len(parts) > 1 else text, "resource_refs": list(selected)}


def abandoned_parent(
    plan: Submission, facts: JsonObject, active: ToolBatchView | None
) -> ToolCallRecord:
    progress = ProgramProgress.restore(plan, facts)
    reason = str(progress.stop) if progress.stop else ""
    if facts.get("settling_batch_id"):
        reason = "Settlement interrupted. External hook effects unknown."
    if active and interrupted_call(active.latest[0]).status == "unknown_outcome":
        reason = "The active tool outcome is unknown. Verify before repeating."
    text = progress.diagnostic("aborted", reason)
    return replace(progress.parent.with_host(diagnostic=text), status="aborted")
