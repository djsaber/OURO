"""Prepare ordered session changes for observed results outside the ledger transaction."""

from collections.abc import Callable
from dataclasses import dataclass, replace

from ouro.app.extensions import HookRunner, SessionMode
from ouro.kernel.message import MessageRecord
from ouro.kernel.session import ModeMutation, SessionSnapshot
from ouro.kernel.submission import settlement_notes, tool_receipt
from ouro.kernel.tool import ToolBatchView, ToolCallRecord, ToolOutcomeRecord
from ouro.kernel.values import JsonObject

from .attempt import RunAttempt


@dataclass(frozen=True, slots=True)
class Settlement:
    calls: tuple[ToolCallRecord, ...]
    results: tuple[ToolOutcomeRecord, ...]
    changes: tuple[tuple[ModeMutation, ...], ...]
    mode_context: tuple[str | None, ...]
    skipped_controls: tuple[str, ...]
    interrupted: bool
    next_activations: tuple[str, ...]

    @property
    def stop(self) -> bool:
        return self.interrupted or any(c.status == "unknown_outcome" for c in self.calls)


@dataclass(frozen=True, slots=True)
class Publication:
    checkpoint: JsonObject
    messages: tuple[MessageRecord, ...]
    changes: tuple[ModeMutation, ...]
    results: tuple[ToolOutcomeRecord, ...]


async def settle(
    attempt: RunAttempt,
    session: SessionSnapshot,
    batch: ToolBatchView,
    before_hook: Callable[[], None],
    *,
    interrupted: bool,
    legacy_observed: set[tuple[str, str, int]],
) -> Settlement:
    changes = []
    stamps = []
    skipped = []
    results = batch.results()
    for call, result in zip(batch.latest, results, strict=True):
        edits: list[ModeMutation] = []
        stamp = None
        if interrupted or call.key in legacy_observed:
            if result.control is not None:
                skipped.append(call.tool_call_id)
        elif call.status == "completed":
            if result.control is not None and not result.is_error:
                mutations = SessionMode.edits(
                    attempt.snapshot,
                    session,
                    str(result.control["owner_id"]),
                    result.control.get("edits"),
                )
                edits.extend(mutations)
                session = replace(session, modes=session.modes.apply(mutations))
                if len(mutations) == 1 and mutations[0].replacement:
                    mode = next(m for m in session.modes.modes if m.mode_id == mutations[0].mode_id)
                    stamp = f"{mode.activation_id}/{mode.revision}"
            async for hook, decision in HookRunner().decisions(
                attempt.snapshot,
                "after_tool_call",
                session,
                {"name": call.tool_name, "result": result.result, "is_error": result.is_error},
                before_invoke=before_hook,
            ):
                mode_id, state = decision.get("mode_id"), decision.get("state")
                if isinstance(mode_id, str) and (state is None or isinstance(state, dict)):
                    mutation = SessionMode.mutation(
                        attempt.snapshot, session, hook.owner_id, mode_id, state
                    )
                    edits.append(mutation)
                    session = replace(session, modes=session.modes.apply((mutation,)))
        changes.append(tuple(edits))
        stamps.append(stamp)
    return Settlement(
        batch.latest,
        results,
        tuple(changes),
        tuple(stamps),
        tuple(skipped),
        interrupted,
        tuple(m.activation_id for m in session.modes.modes),
    )


def publish_receipts(
    settlement: Settlement,
    turn_id: str,
    driver_id: str | None,
    checkpoint: JsonObject,
    suffix: ToolBatchView,
) -> Publication:
    messages = []
    changes: list[ModeMutation] = []
    for call, result, mutations, stamp in zip(
        settlement.calls,
        settlement.results,
        settlement.changes,
        settlement.mode_context,
        strict=True,
    ):
        message = tool_receipt(call, result, turn_id, driver_id=driver_id)
        if stamp:
            message = replace(message, meta={"mode_context": stamp})
        changes.extend(replace(m, after_message_id=message.message_id) for m in mutations)
        messages.append(message)
    skipped = suffix.results()
    for call, result in zip(suffix.calls, skipped, strict=True):
        messages.append(tool_receipt(call, result, turn_id, driver_id=driver_id))
    messages.extend(settlement_notes(turn_id, settlement.skipped_controls, settlement.interrupted))
    return Publication(checkpoint, tuple(messages), tuple(changes), settlement.results + skipped)
