"""Acquire a Session for one input, commit its start and execute its Driver."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from functools import partial
from typing import TYPE_CHECKING, Protocol

from ouro.application.context.prompts import PromptContext
from ouro.application.inputs.admission import InputAdmissionService
from ouro.application.inputs.requests import (
    IncomingRunInput,
    InputSessionSettings,
    PreparedUserInput,
)
from ouro.application.models.catalog import SessionModels
from ouro.application.runs.completion import RunCompletion
from ouro.application.runs.execution import RunDriverExecution
from ouro.application.runs.lifecycle import maybe_active_run, require_current_continuation
from ouro.application.runs.ownership import RunExecutionOwnership, RunReservation
from ouro.application.runs.recovery import RunRecoveryService
from ouro.application.runtime.resources import RunResources
from ouro.core.callbacks import run_blocking
from ouro.core.cancellation import AbortSignal
from ouro.core.errors import SessionBusyError
from ouro.core.events import EventRecord
from ouro.core.inputs import InputRecord, QueuedInput
from ouro.core.messages import MessageRecord
from ouro.core.results import RunResult
from ouro.core.session_ports import RuntimeSessionSnapshot
from ouro.core.state import RunRecord, SessionRecord

if TYPE_CHECKING:
    from ouro.application.runs.lifecycle import RunLifecycle
    from ouro.application.runtime.resources import RuntimeHostBindings
    from ouro.core.state import SessionContinuationRequest


class QueuedInputSelectionChanged(RuntimeError):
    """Another owner changed which accepted input can start."""


class InputMessagePreparer(Protocol):
    def __call__(
        self,
        *,
        session: SessionRecord,
        run: RunRecord,
        inputs: Sequence[QueuedInput],
        is_queued: bool,
        prompt_context: PromptContext | None,
    ) -> tuple[list[MessageRecord], tuple[EventRecord, ...]]: ...


class RunStartExecution:
    def __init__(
        self,
        ownership: RunExecutionOwnership,
        recovery: RunRecoveryService,
        models: SessionModels,
        driver: RunDriverExecution,
        *,
        admission: InputAdmissionService,
        runs: RunLifecycle,
        host: RuntimeHostBindings,
        completion: RunCompletion,
        prepare_messages: InputMessagePreparer,
        prompt_for_run: Callable[[RunRecord, str | None, RunResources], Awaitable[PromptContext]],
        load_units: Callable[[SessionRecord], Awaitable[list[tuple[QueuedInput, ...]]]],
    ) -> None:
        self.runs = runs
        self.host = host
        self.store = runs.store
        self.input_admission = admission
        self.completion = completion
        self.prepare_messages = prepare_messages
        self.prompt_for_run = prompt_for_run
        self.load_units = load_units
        self.ownership = ownership
        self.recovery = recovery
        self.models = models
        self.driver = driver

    async def next_inputs(self, session: SessionRecord) -> list[QueuedInput]:
        pending_units = await self.load_units(session)
        if not pending_units:
            return []
        if len(pending_units) == 1:
            return list(pending_units[0])
        first = pending_units[0][0]
        compatible_units: list[tuple[QueuedInput, ...]] = []
        for unit in pending_units:
            if any(
                member.driver != first.driver
                or member.prompt_policy_checked != first.prompt_policy_checked
                for member in unit
            ):
                break
            compatible_units.append(unit)
        return [item for unit in compatible_units for item in unit]

    async def pending_for_start(
        self, session_id: str, history_epoch: int
    ) -> tuple[list[QueuedInput], RunRecord | None] | None:
        snapshot = await run_blocking(self.store.load_runtime_session, session_id)
        if snapshot.session.history_epoch != history_epoch or snapshot.pending_continuation:
            return None
        active = maybe_active_run(snapshot.runs, history_epoch=history_epoch)
        if active is not None and (
            active.status != "queued" or await run_blocking(self.ownership.is_locked, session_id)
        ):
            return None
        inputs = await self.next_inputs(snapshot.session)
        if not inputs:
            return None
        if active is None:
            return inputs, None
        if inputs[0].prospective_run_id == active.run_id:
            return inputs[:1], active
        return None

    async def execute(
        self,
        snapshot: RuntimeSessionSnapshot,
        run: RunRecord,
        inputs: IncomingRunInput | tuple[QueuedInput, ...],
        *,
        initial: PreparedUserInput | None = None,
        reservation: RunReservation | None = None,
        continuation_request: SessionContinuationRequest | None = None,
        on_run_started: Callable[[RunRecord], None] | None = None,
        on_provider_stream_start: Callable[[], None] | None = None,
        on_input_accepted: Callable[[], None] | None = None,
    ) -> RunResult:
        incoming = inputs if isinstance(inputs, IncomingRunInput) else None
        accepted = inputs if isinstance(inputs, tuple) else ()
        settings = incoming.settings if incoming else InputSessionSettings()
        if incoming is not None:
            await self.input_admission.validate_resources(
                snapshot.session, incoming.resource_refs, incoming.attachments
            )
        elif run.status == "queued":
            await self.input_admission.validate_resources(
                snapshot.session, accepted[0].resource_refs
            )

        store = self.store
        session_id = snapshot.session.session_id

        def competing(current: RuntimeSessionSnapshot) -> RunRecord | None:
            require_current_continuation(current.session, continuation_request)
            if pending := current.pending_continuation:
                raise SessionBusyError(
                    f"session has an unresolved terminal Run continuation: {pending.run_id}"
                )
            active = maybe_active_run(current.runs, history_epoch=current.session.history_epoch)
            if (
                active is not None
                and active.status == run.status == "queued"
                and active.run_id == run.run_id
            ):
                return None
            return active

        async def busy(current: RuntimeSessionSnapshot, active: RunRecord) -> RunResult:
            if incoming is None:
                return RunResult(session=current.session, run=active)
            settings.apply(current.session, executing=True)
            session, _ = await self.input_admission.enqueue(
                current, active, incoming, on_input_accepted=on_input_accepted
            )
            await self.completion.advance_session(session.session_id, session.history_epoch)
            return RunResult(session=session, run=active)

        if active := competing(snapshot):
            return await busy(snapshot, active)
        lock = await self.ownership.acquire(session_id, run.run_id, reservation=reservation)
        if lock is None:
            if incoming is None:
                await self.ownership.wait_for_run_start(session_id)
            latest = await run_blocking(store.load_runtime_session, session_id)
            if active := competing(latest):
                return await busy(latest, active)
            if incoming is None:
                raise QueuedInputSelectionChanged
            raise SessionBusyError(f"session is already locked: {session_id}")

        signal: AbortSignal | None = None
        result: RunResult | None = None
        try:
            current = snapshot
            if await run_blocking(store.load_session_record, session_id) != snapshot.session:
                current = await run_blocking(store.load_runtime_session, session_id)
            current = await self.recovery.reconcile(current)
            if current is not snapshot and (active := competing(current)):
                return await busy(current, active)
            session, adapter = await run_blocking(self.models.bind_session, session_id)
            run = run.model_copy(update={"model": adapter.model.model_id})
            session = settings.apply(session)
            child_successor = (
                bool(accepted) and run.status != "queued" and session.session_kind == "subagent"
            )
            if child_successor:
                if self.host.agents is None:
                    raise ValueError("Child input dispatch requires the Agent service")
                run = await self.host.agents.prepare_child_successor(
                    session, run, input_id=accepted[0].queue_id
                )
            if initial is not None:
                run = await self.driver.bind_start(run, initial.take_snapshot())
            elif run.status == "queued" and run.has_recorded_extension_binding:
                await self.driver.bind_recovery(run)
            else:
                run = await self.driver.bind_current_start(run)
            bound = self.driver.bound_resources(run.run_id)
            catalog = bound.snapshot
            if incoming is not None:
                pending_inputs = [
                    await self.input_admission.materialize(
                        incoming, session.history_epoch, catalog, workspace=session.workspace
                    )
                ]
            else:
                pending_inputs = list(accepted)
            for pending_input in pending_inputs:
                await self.input_admission.validate_resources(
                    session,
                    pending_input.resource_refs,
                    pending_input.attachments,
                )
            if initial is None:
                await self.input_admission.evaluate_policies(
                    session=session,
                    run=run,
                    inputs=pending_inputs,
                    catalog=catalog,
                )
            prompt_context = (
                await self.prompt_for_run(run, session.workspace, bound)
                if any(item.source_history is not None for item in pending_inputs)
                else None
            )
            if accepted:
                start_queued = partial(
                    self.start_queued,
                    run=run,
                    snapshot=current,
                    inputs=pending_inputs,
                    prompt_context=prompt_context,
                    continuation_request=continuation_request,
                )
                if child_successor:
                    assert self.host.agents is not None
                    started = await self.host.agents.start_child_successor(
                        session, run, start_queued
                    )
                else:
                    started = await run_blocking(start_queued)
                session, run, committed_events = started
            else:
                input_messages, input_events = await run_blocking(
                    self.prepare_messages,
                    session=session,
                    run=run,
                    inputs=pending_inputs,
                    prompt_context=prompt_context,
                    is_queued=False,
                )
                session, run, committed_events = await run_blocking(
                    self.runs.start,
                    session=session,
                    session_settings=settings,
                    run=run,
                    snapshot=current,
                    input_messages=tuple(input_messages),
                    accepted_inputs=tuple(
                        InputRecord(session_id=session.session_id, item=item)
                        for item in pending_inputs
                    ),
                    consumed_inputs=tuple(item.queue_id for item in pending_inputs),
                    events=input_events,
                )

            if on_run_started is not None:
                on_run_started(run)
            await self.runs.events.publish_committed(committed_events)
            if on_input_accepted is not None:
                for _ in pending_inputs:
                    on_input_accepted()

            signal = await self.ownership.activate_signal(session_id, run.run_id)
            result = await self.driver.execute(
                session=session,
                run=run,
                abort_signal=signal,
                on_provider_stream_start=on_provider_stream_start,
            )
        finally:
            try:
                if signal is not None:
                    await self.ownership.release_signal(run.run_id, signal)
            finally:
                try:
                    if result is None:
                        self.driver.release_resources(run.run_id)
                finally:
                    await self.ownership.release(run.run_id, lock)
        return await self.completion.finish(result)

    def start_queued(
        self,
        *,
        run: RunRecord,
        snapshot: RuntimeSessionSnapshot,
        inputs: list[QueuedInput],
        prompt_context: PromptContext | None = None,
        continuation_request: SessionContinuationRequest | None = None,
    ) -> tuple[SessionRecord, RunRecord, tuple[EventRecord, ...]]:
        """Cross one selected queue batch into canonical history under one mutation."""

        with self.store.session_mutation(run.session_id):
            latest_session = self.store.load_session_record(run.session_id)
            if not self.input_admission.queued_inputs.matches_pending(latest_session, inputs):
                raise QueuedInputSelectionChanged
            messages, input_events = self.prepare_messages(
                session=latest_session,
                run=run,
                inputs=inputs,
                is_queued=True,
                prompt_context=prompt_context,
            )
            return self.runs.start(
                session=latest_session,
                run=run,
                snapshot=snapshot,
                input_messages=tuple(messages),
                consumed_inputs=tuple(item.queue_id for item in inputs),
                events=input_events,
                continuation_request=continuation_request,
            )
