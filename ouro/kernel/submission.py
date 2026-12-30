"""Frozen order, admission and scheduling decisions for one tool submission."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import cast

from .errors import ConflictError
from .exchange import read_observation
from .message import ExchangeKey, MessageRecord
from .tool import ToolBatchView, ToolCallRecord, ToolDefinition, ToolOutcomeRecord, diagnostic
from .values import Json, JsonObject, new_id

# A native binding, a public reason for refusal, or no information about the name.
type _Admission = JsonObject | str | None


def model_calls(message: MessageRecord) -> tuple[ToolCallRecord, ...]:
    return tuple(
        ToolCallRecord(
            str(
                message.turn_id
                if "admission" in block
                else block.get("batch_id") or message.turn_id or ""
            ),
            str(block["tool_call_id"]),
            index if isinstance(index := block.get("index"), int) else i,
            str(block["name"]),
            args,
            interaction={
                k: v
                for k, v in admission.items()
                if k in {"mode_activations", "binding", "unavailable"}
            }
            if isinstance(admission := block.get("admission"), dict)
            else None,
        )
        for i, block in enumerate(message.content if isinstance(message.content, list) else ())
        if block.get("type") == "tool_call" and isinstance(args := block.get("arguments"), dict)
    )


@dataclass(frozen=True, slots=True)
class Submission:
    identity: str
    turn_id: str
    producer: str
    calls: tuple[ToolCallRecord, ...]
    admissions: Mapping[str, _Admission]
    exclusive_conflict: bool = False

    @classmethod
    def admit(
        cls,
        calls: tuple[ToolCallRecord, ...],
        offered: Mapping[str, ToolDefinition],
        concurrency: int,
        *,
        message: MessageRecord | None = None,
        unavailable_hint: Callable[[str], str | None] = lambda _: None,
    ) -> Submission:
        if (
            not calls
            or len({c.tool_call_id for c in calls}) != len(calls)
            or any(
                not c.tool_call_id or not c.tool_name or not isinstance(c.arguments, dict)
                for c in calls
            )
        ):
            raise ConflictError("invalid tool submission")
        identity = message.message_id if message else new_id("submission")
        turn = calls[0].batch_id if message else identity
        admissions: dict[str, _Admission] = {}
        behaviors = []
        for call in calls:
            name = call.tool_name
            definition = offered.get(name)
            if name not in admissions:
                admissions[name] = definition.binding if definition else unavailable_hint(name)
            behaviors.append(definition.batch_behavior if definition else "serial")
        reject = len(calls) > 1 and "exclusive" in behaviors
        grouped = []
        size = 0
        batch_id = new_id("batch")
        for i, call in enumerate(calls):
            if (
                i
                and not reject
                and (
                    size >= concurrency
                    or behaviors[i] != "parallel"
                    or behaviors[i - 1] != "parallel"
                )
            ):
                batch_id = new_id("batch")
                size = 0
            grouped.append(
                ToolCallRecord(
                    batch_id,
                    call.tool_call_id,
                    call.seq if message else i,
                    call.tool_name,
                    call.arguments,
                )
            )
            size += 1
        return cls(
            identity, turn, "model" if message else "driver", tuple(grouped), admissions, reject
        )._bind()

    def _bind(self) -> Submission:
        """Freeze a binding or a rejection before any live tool checks can run."""
        frozen = []
        for call in self.calls:
            decision = self.admissions[call.tool_name]
            if isinstance(decision, dict):
                call = replace(call, interaction={"binding": decision})
            else:
                call = replace(call, interaction=None)
                if not self.exclusive_conflict:
                    call = call.unavailable(decision)
            if self.exclusive_conflict:
                call = call.failure(
                    "exclusive_conflict", "exclusive tool requires a single-call batch"
                )
            frozen.append(call.with_host(submission_id=self.identity))
        return replace(self, calls=tuple(frozen))

    def checkpoint(self, *, activations: Json = None) -> JsonObject:
        data: JsonObject = {
            "id": self.identity,
            "turn_id": self.turn_id,
            "admissions": cast(JsonObject, self.admissions),
        }
        if self.exclusive_conflict:
            data["exclusive_conflict"] = True
        if self.producer == "driver":
            data["mode_activations"] = activations
            data["items"] = [
                {
                    "batch": c.batch_id,
                    "id": c.tool_call_id,
                    "name": c.tool_name,
                    "arguments": c.arguments,
                }
                for c in self.calls
            ]
        return {"producer": self.producer, "next_index": 0, "submission": data}

    @classmethod
    def restore(cls, checkpoint: JsonObject, message: MessageRecord | None) -> Submission:
        data = cast(JsonObject, checkpoint["submission"])
        if message:
            if message.message_id != data["id"] or message.turn_id != data["turn_id"]:
                raise ConflictError("tool submission belongs to another response")
            calls = model_calls(message)
        else:
            rows = cast(list[JsonObject], data.get("items", []))
            calls = tuple(
                ToolCallRecord(
                    str(row["batch"]),
                    str(row["id"]),
                    i,
                    str(row["name"]),
                    cast(JsonObject, row["arguments"]),
                )
                for i, row in enumerate(rows)
            )
        plan = cls.from_calls(checkpoint, calls)
        plan._check_position(checkpoint)
        return plan._bind()

    @classmethod
    def from_calls(cls, checkpoint: JsonObject, calls: tuple[ToolCallRecord, ...]) -> Submission:
        """Pair the checkpoint with calls already admitted in this turn."""
        data = cast(JsonObject, checkpoint["submission"])
        # Older submissions recorded only bindings, with null for every unavailable name.
        admissions = data["admissions"] if "admissions" in data else data["bindings"]
        return cls(
            str(data["id"]),
            str(data["turn_id"]),
            str(checkpoint["producer"]),
            calls,
            cast(dict[str, _Admission], admissions),
            data.get("exclusive_conflict") is True,
        )

    def _check_position(self, facts: JsonObject) -> None:
        cursor, phase = facts["next_index"], facts["phase"]
        if (
            type(cursor) is not int
            or not 0 <= cursor <= len(self.calls)
            or phase not in ("model_tools", "tools", "after_tools")
            or phase == "model_tools"
            and (cursor or self.producer != "model")
            or (phase == "after_tools") != (cursor == len(self.calls) or "skipped" in facts)
        ):
            raise ConflictError("invalid tool progress")
        if cursor < len(self.calls):
            self.group(cursor)

    def advance(
        self, checkpoint: JsonObject, end: int, *, skipped: str | None = None
    ) -> JsonObject:
        """Advance after one group, including the single parent of a program."""
        facts = checkpoint.copy()
        facts["next_index"] = end
        if skipped is not None:
            facts["skipped"] = skipped
        if end == len(self.calls) or skipped is not None:
            facts["phase"] = "after_tools"
            facts.pop("program", None)
        return facts

    def skipped_calls(self, facts: JsonObject) -> tuple[ToolCallRecord, ...]:
        if "skipped" not in facts:
            return ()
        end = cast(int, facts["next_index"])
        return tuple(
            replace(
                c.with_host(error_code="aborted", diagnostic=str(facts["skipped"])),
                status="aborted",
            )
            for c in self.calls[end:]
        )

    def permitted_behaviors(self, group_size: int) -> tuple[str, ...]:
        if len(self.calls) == 1:
            return ("serial", "parallel", "exclusive")
        return ("parallel",) if group_size > 1 else ("serial", "parallel")

    def group(self, start: int) -> tuple[ToolCallRecord, ...]:
        if not 0 <= start < len(self.calls) or (
            start and self.calls[start - 1].batch_id == self.calls[start].batch_id
        ):
            raise ConflictError("invalid tool group position")
        end = start + 1
        while end < len(self.calls) and self.calls[end].batch_id == self.calls[start].batch_id:
            end += 1
        return self.calls[start:end]


def tool_receipt(
    call: ToolCallRecord,
    outcome: ToolOutcomeRecord,
    turn_id: str | None,
    *,
    driver_id: str | None = None,
) -> MessageRecord:
    # Diagnostics have no stored observation. Time them once at publication, never on replay.
    result = outcome.result if call.status == "completed" else call.timed_result(outcome.result)
    return MessageRecord(
        "tool_result",
        [
            {
                "type": "tool_result",
                "producer": "driver" if driver_id else "model",
                "started_at": call.started_at.isoformat() if call.started_at else None,
                "driver_id": driver_id,
                "tool_call_id": call.tool_call_id,
                "batch_id": call.batch_id,
                "status": call.status,
                "name": call.tool_name,
                "result": result,
                "is_error": outcome.is_error,
            }
        ],
        turn_id=turn_id,
        resource_ids=outcome.resource_ids,
        meta={"session_observations": [observation]}
        if (observation := read_observation(call, outcome))
        else {},
    )


def interrupted_call(call: ToolCallRecord) -> ToolCallRecord:
    if call.status == "running":
        return call.failure("interrupted", "Execution interrupted.", uncertain=True)
    if call.status.startswith("waiting_") or call.status == "ready":
        reason = "Tool wait aborted." if call.status.startswith("waiting_") else "Tool not started."
        return replace(call.with_host(diagnostic=reason, wait_id=None), status="aborted")
    return call


def settlement_notes(
    turn_id: str | None, skipped: tuple[str, ...], interrupted: bool
) -> list[MessageRecord]:
    messages = []
    if skipped:
        messages.append(
            MessageRecord(
                "harness",
                "ToolBusinessEffectsNotApplied: interrupted session changes were not "
                "applied for " + ", ".join(skipped),
                turn_id=turn_id,
            )
        )
    if interrupted:
        messages.append(
            MessageRecord(
                "harness",
                "ToolHookOutcomeUnknown: external effects of interrupted tool callbacks "
                "are unknown. Verify before repeating.",
                turn_id=turn_id,
            )
        )
    return messages


def close_requests(
    pending: dict[ExchangeKey, MessageRecord], history: ToolBatchView, *, hook_interrupted: bool
) -> tuple[MessageRecord, ...]:
    calls = {
        (c.host.get("submission_id", c.batch_id), c.tool_call_id): c
        for c in history.latest
        if "parent_call_id" not in c.host
    }
    observed = {o.key: o for o in history.outcomes}
    receipts = []
    skipped: dict[str | None, list[str]] = {}
    originals = {}
    for (_, turn_id, identity), message in pending.items():
        skipped.setdefault(turn_id, [])
        call = calls.get((message.message_id, identity)) or calls.get((turn_id, identity))
        if not call:
            if message.message_id not in originals:
                originals[message.message_id] = {c.tool_call_id: c for c in model_calls(message)}
            call = originals[message.message_id][identity]
        call = interrupted_call(call)
        if call.status == "completed" or call.status == "failed" and not call.host:
            result = observed[call.key]
            if result.control is not None:
                skipped[turn_id].append(identity)
        else:
            result = diagnostic(call)
        receipts.append(tool_receipt(call, result, turn_id))
    for turn_id, ids in skipped.items():
        receipts.extend(settlement_notes(turn_id, tuple(ids), hook_interrupted))
    return tuple(receipts)
