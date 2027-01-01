"""Prepare ordered session changes for observed results outside the ledger transaction."""

from collections.abc import Callable
from dataclasses import dataclass, replace

from ouro.app.extensions import HookRunner, SessionMode
from ouro.kernel.errors import ConflictError
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunCheckpoint
from ouro.kernel.session import ModeMutation, SessionSnapshot
from ouro.kernel.submission import settlement_notes, tool_receipt
from ouro.kernel.tool import ToolBatchView, ToolCallRecord, ToolOutcomeRecord

from .attempt import RunAttempt


@dataclass(frozen=True, slots=True)
class Settlement:
    calls: tuple[ToolCallRecord, ...]
    results: tuple[ToolOutcomeRecord, ...]
    changes: tuple[tuple[ModeMutation, ...], ...]
    skipped_controls: tuple[str, ...]
    interrupted: bool
    next_activations: tuple[str, ...]
    rejected_controls: tuple[tuple[str, str], ...] = ()

    @property
    def stop(self) -> bool:
        return self.interrupted or any(c.status == "unknown_outcome" for c in self.calls)


@dataclass(frozen=True, slots=True)
class Publication:
    checkpoint: RunCheckpoint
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
) -> Settlement:
    changes = []
    skipped = []
    rejected: list[tuple[str, str]] = []
    results = batch.results()
    for call, result in zip(batch.latest, results, strict=True):
        edits: list[ModeMutation] = []
        if interrupted:
            if result.control is not None:
                skipped.append(call.tool_call_id)
        elif call.status == "completed":
            if result.control is not None and not result.is_error:
                try:
                    mutations = SessionMode.edits(
                        attempt.snapshot,
                        session,
                        str(result.control["owner_id"]),
                        result.control.get("edits"),
                    )
                    modes = session.modes.apply(mutations)
                except ConflictError as exc:
                    rejected.append((call.tool_call_id, str(exc)))
                else:
                    edits.extend(mutations)
                    session = replace(session, modes=modes)
            async for hook, decision in HookRunner().decisions(
                attempt.snapshot,
                "after_tool_call",
                session,
                {"name": call.tool_name, "result": result.result, "is_error": result.is_error},
                before_invoke=before_hook,
            ):
                if "mode_id" in decision:
                    mutations = SessionMode.edits(
                        attempt.snapshot, session, hook.owner_id, [decision]
                    )
                    edits.extend(mutations)
                    session = replace(session, modes=session.modes.apply(mutations))
        changes.append(tuple(edits))
    return Settlement(
        batch.latest,
        results,
        tuple(changes),
        tuple(skipped),
        interrupted,
        tuple(m.activation_id for m in session.modes.modes),
        tuple(rejected),
    )


def publish_receipts(
    settlement: Settlement,
    turn_id: str,
    driver_id: str | None,
    checkpoint: RunCheckpoint,
    suffix: ToolBatchView,
) -> Publication:
    messages = []
    changes: list[ModeMutation] = []
    for call, result, mutations in zip(
        settlement.calls,
        settlement.results,
        settlement.changes,
        strict=True,
    ):
        message = tool_receipt(call, result, turn_id, driver_id=driver_id)
        changes.extend(replace(m, after_message_id=message.message_id) for m in mutations)
        messages.append(message)
    skipped = suffix.results()
    for call, result in zip(suffix.calls, skipped, strict=True):
        messages.append(tool_receipt(call, result, turn_id, driver_id=driver_id))
    messages.extend(
        settlement_notes(
            turn_id,
            settlement.skipped_controls,
            settlement.interrupted,
            rejected=settlement.rejected_controls,
        )
    )
    return Publication(checkpoint, tuple(messages), tuple(changes), settlement.results + skipped)
