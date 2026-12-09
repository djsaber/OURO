from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass
from itertools import islice
from typing import Literal

from ouro.application.contracts.execution import HostInputReceipt
from ouro.application.contracts.sessions import QueuedUserInputView as QueuedUserInputView
from ouro.application.inputs.requests import InputSessionSettings
from ouro.core.base import new_id, utc_now
from ouro.core.errors import PersistenceError
from ouro.core.events import EventRecord
from ouro.core.input_content import InputSkillReference
from ouro.core.inputs import InputRecord, InputState, InputStateChange
from ouro.core.inputs import QueuedInput as QueuedInput
from ouro.core.inputs import QueuedInputMode as QueuedInputMode
from ouro.core.messages import MessageRecord, SkillActivationContent
from ouro.core.run_drivers import RunDriverBinding
from ouro.core.run_transitions import plan_run_transition
from ouro.core.session_commits import SessionCommit, SessionCommitConflict, SessionCommitResult
from ouro.core.session_controls import (
    AttributedSessionInputBatch,
    HostSessionInput,
    SessionControlActivation,
)
from ouro.core.session_ports import PendingInputReader, RuntimeSessionSnapshot, SessionRepository
from ouro.core.state import RunRecord, SessionRecord


@dataclass(frozen=True)
class InputQueueChange:
    inputs: tuple[InputRecord, ...]
    changes: tuple[InputStateChange, ...]

    def batch_event(self, session: SessionRecord, *, queue_size: int | None = None) -> EventRecord:
        """A command identifies its first input; a standalone enqueue reports the queue size."""
        first = self.inputs[0].item
        payload: dict[str, object] = {
            "batch_id": first.batch_id,
            "queue_ids": [record.item.queue_id for record in self.inputs],
            "batch_size": len(self.inputs),
            "mode": first.mode,
            "plugin_id": first.plugin_id,
            "contribution_id": first.contribution_id,
            "coalesce_key": first.coalesce_key,
            "superseded_queue_ids": [change.input_id for change in self.changes],
        }
        if queue_size is None:
            payload.update(
                queue_id=first.queue_id,
                source=first.source,
                role=first.role,
                semantic_tag=first.semantic_tag,
            )
        else:
            payload["queue_size"] = queue_size
        return EventRecord(
            session_id=session.session_id,
            run_id=session.active_run_id,
            event_type="session_input_batch_queued",
            payload=payload,
        )


def reserved_input(store: PendingInputReader, session: SessionRecord) -> QueuedInput | None:
    """Return the queue head bound to the Session's reserved Run."""
    if session.active_run_id is None or not session.pending_input_ids:
        return None
    record = store.load_input(session.session_id, session.pending_input_ids[0])
    if record is None or record.item.prospective_run_id != session.active_run_id:
        return None
    return record.item


class PendingInputs:
    """Read eligible inputs and their frozen Driver bindings from the current history."""

    def __init__(self, store: PendingInputReader) -> None:
        self.store = store

    def _state(self, session_id: str, input_id: str) -> InputState:
        state = self.store.load_input_state(session_id, input_id)
        if state is None:
            raise PersistenceError(f"accepted input state not found: {input_id}")
        return state

    def _pending_state(self, session: SessionRecord, input_id: str) -> InputState:
        state = self._state(session.session_id, input_id)
        if state.status != "pending":
            raise PersistenceError(f"Session queue references a terminal input: {input_id}")
        return state

    def _pending_item(self, session: SessionRecord, state: InputState) -> QueuedInput | None:
        if not state.valid_in_history(session.history_epoch):
            return None
        record = self.store.load_input(session.session_id, state.input_id)
        if record is None:
            raise PersistenceError(f"accepted input body not found: {state.input_id}")
        if not state.matches_intent(record):
            raise PersistenceError("input lifecycle routing does not match its accepted intent")
        item = record.item
        if item.history_epoch != session.history_epoch:
            item = item.model_copy(
                update={
                    "history_epoch": session.history_epoch,
                    "prompt_policy_checked": False,
                    "prospective_run_id": None,
                    "extension_catalog_id": None,
                    "extension_generations": (),
                }
            )
        return item

    def _eligible_items(
        self, session: SessionRecord, *, mode: QueuedInputMode | None
    ) -> Iterator[QueuedInput]:
        for input_id in session.pending_input_ids:
            state = self._pending_state(session, input_id)
            if mode is not None and state.mode != mode:
                continue
            item = self._pending_item(session, state)
            if item is not None:
                yield item

    def eligible_session(
        self,
        session: SessionRecord,
        *,
        mode: QueuedInputMode | None = None,
        limit: int | None = None,
    ) -> list[QueuedInput]:
        with self.store.session_read(session.session_id):
            session = self.store.load_session_record(session.session_id)
            return list(islice(self._eligible_items(session, mode=mode), limit))

    def dispatch_status(
        self, session_id: str, history_epoch: int
    ) -> Literal["empty", "blocked", "ready"]:
        """Inspect the queue head. The executor selects and claims the input at start."""
        session = self.store.load_session_record(session_id)
        if session.history_epoch != history_epoch or not session.pending_input_ids:
            return "empty"
        if session.active_run_id is not None and reserved_input(self.store, session) is None:
            return "blocked"
        return "ready"

    def has_pending_steering(self, session_id: str) -> bool:
        with self.store.session_read(session_id):
            session = self.store.load_session_record(session_id)
            states = (
                self._pending_state(session, input_id) for input_id in session.pending_input_ids
            )
            return any(
                state.mode == "steer" and state.valid_in_history(session.history_epoch)
                for state in states
            )

    def bound_drivers(self, session: SessionRecord) -> tuple[RunDriverBinding, ...]:
        return tuple(
            item.driver for item in self.eligible_session(session) if item.driver is not None
        )

    def cancelled_by_withdrawal(self, session: SessionRecord) -> tuple[str, ...]:
        return tuple(
            identity
            for identity in session.pending_input_ids
            if not self._pending_state(session, identity).valid_in_history(
                session.history_epoch + 1
            )
        )

    def owned_by_controls(
        self,
        session: SessionRecord,
        released: tuple[SessionControlActivation, ...],
    ) -> dict[str, list[str]]:
        owners = {(item.controller_id, item.activation_id) for item in released}
        queued: dict[str, list[str]] = {}
        for identity in session.pending_input_ids:
            state = self._pending_state(session, identity)
            activation = state.session_control_activation_id
            if (
                activation is not None
                and (state.session_control_controller_id, activation) in owners
            ):
                queued.setdefault(activation, []).append(identity)
        return queued


class QueuedInputQueue(PendingInputs):
    """FIFO references to accepted inputs; bodies are immutable independent facts."""

    def __init__(self, store: SessionRepository) -> None:
        self.store: SessionRepository = store

    def are_consumed(self, session_id: str, input_ids: Iterable[str]) -> bool:
        with self.store.session_read(session_id):
            return all(
                self._state(session_id, identity).status == "consumed" for identity in input_ids
            )

    def accept_host(
        self,
        session_id: str,
        request: HostSessionInput,
        *,
        select_driver: Callable[[str | None], RunDriverBinding | None] | None = None,
        reserve_run: Callable[[SessionRecord], RunRecord | None] | None = None,
    ) -> tuple[HostInputReceipt, tuple[EventRecord, ...]]:
        queue_id = request.queue_id or new_id("queued")
        with self.store.session_read(session_id):
            session = self.store.load_session_record(session_id)
            if receipt := self._host_receipt(session, request, queue_id):
                return receipt, ()
        # A retry uses its original binding. Select new work outside the storage lock.
        if request.driver_id is not None and select_driver is None:
            raise ValueError("Host input Driver selection is unavailable")
        driver = select_driver(request.driver_id) if select_driver is not None else None
        with self.store.session_mutation(session_id):
            session = self.store.load_session_record(session_id)
            if receipt := self._host_receipt(session, request, queue_id):
                return receipt, ()
            item = _queued_host_input(session, request, queue_id=queue_id, driver=driver)
            run = reserve_run(session) if reserve_run is not None else None
            if run is not None:
                item = item.model_copy(update={"prospective_run_id": run.run_id})
            committed = self._commit_input(session, item, reserve_run=run)
        return (
            HostInputReceipt(session_id=session_id, queue_id=queue_id, accepted_at=item.queued_at),
            committed.events,
        )

    def _host_receipt(
        self, session: SessionRecord, request: HostSessionInput, queue_id: str
    ) -> HostInputReceipt | None:
        if request.history_epoch is not None and request.history_epoch != session.history_epoch:
            raise SessionCommitConflict("Host input belongs to withdrawn Session history")
        record = self.store.load_input(session.session_id, queue_id)
        if record is None:
            return None
        existing = record.item
        _validate_host_input(existing, request)
        state = self._state(session.session_id, existing.queue_id)
        if state.status in {"cancelled", "withdrawn"}:
            raise ValueError("Host input was already accepted and has been withdrawn or cancelled")
        message = (
            self.store.load_message(session.session_id, state.message_ids[-1])
            if state.message_ids
            else None
        )
        return HostInputReceipt(
            session_id=session.session_id,
            queue_id=existing.queue_id,
            accepted_at=existing.queued_at,
            message_id=message.message_id if message else None,
            run_id=message.run_id if message else None,
        )

    def enqueue(
        self,
        session_id: str,
        item: QueuedInput,
        *,
        session_settings: InputSessionSettings | None = None,
    ) -> tuple[SessionRecord, QueuedInput, tuple[EventRecord, ...]]:
        with self.store.session_mutation(session_id):
            latest = self.store.load_session_record(session_id)
            if item.history_epoch != latest.history_epoch:
                raise SessionCommitConflict("Queued input belongs to withdrawn Session history")
            record = self.store.load_input(latest.session_id, item.queue_id)
            if record is not None:
                if not same_input_submission(record, InputRecord(session_id=session_id, item=item)):
                    raise ValueError("Input id is already bound to another input")
                state = self._state(latest.session_id, item.queue_id)
                if state.status in {"cancelled", "withdrawn"}:
                    raise ValueError(
                        "Input was already accepted and has been withdrawn or cancelled"
                    )
                return latest, record.item, ()
            committed = self._commit_input(latest, item, session_settings)
        return committed.session, item, committed.events

    def _commit_input(
        self,
        session: SessionRecord,
        item: QueuedInput,
        settings: InputSessionSettings | None = None,
        *,
        reserve_run: RunRecord | None = None,
    ) -> SessionCommitResult:
        """Publish one new input under the mutation that checked its identity."""
        staged = self.stage_batch(session, (item,))
        configured = settings.apply(session) if settings is not None else session
        if configured is not session and self.store.is_session_locked(session.session_id):
            assert settings is not None
            settings.apply(session, executing=True)
        runs: tuple[RunRecord, ...] = ()
        if reserve_run is not None:
            transition = plan_run_transition(configured, current_run=None, next_run=reserve_run)
            configured, runs = transition.session, (transition.run,)
        return self.store.commit_session(
            SessionCommit(
                before=session,
                after=configured if configured is not session else None,
                runs=runs,
                inputs=staged.inputs,
                input_changes=staged.changes,
                events=(
                    queued_input_event(
                        session, item, len(session.pending_input_ids) + 1 - len(staged.changes)
                    ),
                ),
            )
        )

    def enqueue_plugin_batch(
        self,
        session: SessionRecord,
        batch: AttributedSessionInputBatch,
        *,
        driver: RunDriverBinding | None = None,
        caused_by_run_id: str | None = None,
    ) -> tuple[SessionCommitResult, tuple[QueuedInput, ...]]:
        """Atomically enqueue one ordered input unit and supersede its pending projection."""
        items = queued_plugin_batch(
            session, batch, driver=driver, caused_by_run_id=caused_by_run_id
        )
        with self.store.session_mutation(session.session_id):
            latest = self.store.load_session_record(session.session_id)
            staged = self.stage_batch(latest, items)
            queue_size = len(latest.pending_input_ids) + len(staged.inputs) - len(staged.changes)
            committed = self.store.commit_session(
                SessionCommit(
                    before=latest,
                    inputs=staged.inputs,
                    input_changes=staged.changes,
                    events=(staged.batch_event(latest, queue_size=queue_size),),
                )
            )
        return committed, items

    def stage_command_batches(
        self,
        request: SessionCommit,
        batches: tuple[tuple[QueuedInput, ...], ...],
    ) -> SessionCommit:
        """Resolve replacements against the queue under the command's commit lock."""
        session = request.before
        if any(items[0].coalesce_key is not None for items in batches):
            session = self.store.load_session_record(session.session_id)
        inputs = list(request.inputs)
        changes = {change.input_id: change for change in request.input_changes}
        events = list(request.events)
        for items in batches:
            staged = self.stage_batch(
                session, items, staged_inputs=inputs, cancelled_ids=changes.keys()
            )
            inputs.extend(staged.inputs)
            changes.update((change.input_id, change) for change in staged.changes)
            events.append(staged.batch_event(request.before))
        return request.model_copy(
            update={
                "inputs": tuple(inputs),
                "input_changes": tuple(changes.values()),
                "events": tuple(events),
            }
        )

    def stage_batch(
        self,
        session: SessionRecord,
        queued_items: tuple[QueuedInput, ...],
        *,
        staged_inputs: Sequence[InputRecord] = (),
        cancelled_ids: Collection[str] = (),
    ) -> InputQueueChange:
        """Stage a bound unit against the Session history used for this write."""
        first = queued_items[0]
        if first.history_epoch != session.history_epoch:
            raise SessionCommitConflict("Queued input belongs to withdrawn Session history")
        changes = []
        if first.coalesce_key is not None:
            prepared = {record.item.queue_id: record for record in staged_inputs}
            for input_id in (*session.pending_input_ids, *prepared):
                if input_id in cancelled_ids:
                    continue
                state = (
                    InputState.pending(prepared[input_id])
                    if input_id in prepared
                    else self._pending_state(session, input_id)
                )
                if (
                    state.source == first.source
                    and state.plugin_id == first.plugin_id
                    and state.contribution_id == first.contribution_id
                    and state.coalesce_key == first.coalesce_key
                ):
                    item = (
                        prepared[input_id].item
                        if input_id in prepared
                        else self._pending_item(session, state)
                    )
                    if item is not None:
                        changes.append(InputStateChange(input_id=item.queue_id, status="cancelled"))
        return InputQueueChange(
            inputs=tuple(
                InputRecord(session_id=session.session_id, item=item) for item in queued_items
            ),
            changes=tuple(changes),
        )

    def eligible(
        self,
        snapshot: RuntimeSessionSnapshot,
        *,
        mode: QueuedInputMode | None = None,
        limit: int | None = None,
    ) -> list[QueuedInput]:
        return self.eligible_session(snapshot.session, mode=mode, limit=limit)

    def eligible_units(
        self,
        snapshot: RuntimeSessionSnapshot,
        *,
        mode: QueuedInputMode | None = None,
        limit: int | None = None,
    ) -> list[tuple[QueuedInput, ...]]:
        return self.eligible_units_session(snapshot.session, mode=mode, limit=limit)

    def eligible_units_session(
        self,
        session: SessionRecord,
        *,
        mode: QueuedInputMode | None = None,
        limit: int | None = None,
    ) -> list[tuple[QueuedInput, ...]]:
        with self.store.session_read(session.session_id):
            session = self.store.load_session_record(session.session_id)
            items = self._eligible_items(session, mode=mode)
            units: list[tuple[QueuedInput, ...]] = []
            for item in items:
                candidate: tuple[QueuedInput, ...]
                if item.batch_id is None:
                    candidate = (item,)
                else:
                    assert item.batch_size is not None
                    candidate = (item, *islice(items, item.batch_size - 1))
                    if (
                        len(candidate) != item.batch_size
                        or any(member.batch_id != item.batch_id for member in candidate)
                        or any(member.driver != item.driver for member in candidate)
                        or [member.batch_index for member in candidate]
                        != list(range(item.batch_size))
                    ):
                        raise PersistenceError("accepted input batch is incomplete")
                units.append(candidate)
                if limit is not None and len(units) >= limit:
                    break
            return units

    def matches_pending(self, session: SessionRecord, inputs: Sequence[QueuedInput]) -> bool:
        """An archive replacement can reuse selected IDs before execution acquires the lock."""
        for item in inputs:
            state = self._state(session.session_id, item.queue_id)
            if state.status != "pending" or self._pending_item(session, state) != item:
                return False
        return True

    def peek(self, snapshot: RuntimeSessionSnapshot) -> QueuedInput | None:
        items = self.eligible(snapshot, limit=1)
        return items[0] if items else None

    def find_session(self, session: SessionRecord, queue_id: str) -> QueuedInput | None:
        with self.store.session_read(session.session_id):
            session = self.store.load_session_record(session.session_id)
            if queue_id not in session.pending_input_ids:
                return None
            return self._pending_item(session, self._pending_state(session, queue_id))

    def cancel_user_input(
        self, *, session_id: str, queue_id: str
    ) -> tuple[SessionRecord, QueuedInput, tuple[EventRecord, ...]] | None:
        with self.store.session_mutation(session_id):
            latest = self.store.load_session_record(session_id)
            item = self.find_session(latest, queue_id)
            if item is None or item.source != "user":
                return None
            committed = self.store.commit_session(
                SessionCommit(
                    before=latest,
                    input_changes=(InputStateChange(input_id=queue_id, status="cancelled"),),
                    events=(
                        EventRecord(
                            session_id=session_id,
                            run_id=latest.active_run_id,
                            event_type="queued_input_cancelled",
                            payload={
                                "queue_id": item.queue_id,
                                "mode": item.mode,
                                "source": item.source,
                            },
                        ),
                    ),
                )
            )
            return committed.session, item, committed.events


def queued_input_event(session: SessionRecord, item: QueuedInput, queue_size: int) -> EventRecord:
    """Notify acceptance using routing metadata; the Input keeps its body."""
    return EventRecord(
        session_id=session.session_id,
        run_id=session.active_run_id,
        event_type="follow_up_input_queued"
        if item.mode == "follow_up"
        else "steering_input_queued",
        payload={
            "queue_id": item.queue_id,
            "mode": item.mode,
            "queue_size": queue_size,
            "resource_refs": list(item.resource_refs),
            "source": item.source,
            "role": item.role,
            "semantic_tag": item.semantic_tag,
            "host_source_id": item.host_source_id,
            "delegation_id": item.delegation_id,
            "plugin_id": item.plugin_id,
            "contribution_id": item.contribution_id,
            "skill_names": [skill.name for skill in item.skill_activations],
        },
    )


def input_message_events(
    run: RunRecord,
    inputs: Sequence[QueuedInput],
    messages: Sequence[MessageRecord],
    *,
    queued: bool,
    turn_id: str | None = None,
) -> tuple[EventRecord, ...]:
    """Reference the last message of each accepted input's indivisible frame."""
    by_input = {message.input_id: message for message in messages}
    events = []
    for item in inputs:
        message = by_input[item.queue_id]
        kind = (
            "queued_input_consumed"
            if turn_id is not None
            else {"host": "host_message_added", "plugin": "plugin_message_added"}.get(
                item.source, "user_message_added"
            )
        )
        payload: dict[str, object] = {
            "message_id": message.message_id,
            "source": item.source,
            "host_source_id": item.host_source_id,
            "plugin_id": item.plugin_id,
            "contribution_id": item.contribution_id,
        }
        if turn_id is not None:
            payload.update(queue_id=item.queue_id, mode=item.mode, turn_id=turn_id)
        else:
            payload.update(
                queued_input_id=item.queue_id if queued else None,
                role=message.role,
                semantic_tag=message.semantic_tag,
                resource_refs=list(item.resource_refs),
                skill_names=[skill.name for skill in item.skill_activations],
            )
        events.append(
            EventRecord(
                session_id=run.session_id,
                run_id=run.run_id,
                turn_id=turn_id,
                event_type=kind,
                payload=payload,
            )
        )
    return tuple(events)


def project_pending_user_inputs(
    session: SessionRecord,
    inputs: list[QueuedInput],
) -> tuple[QueuedUserInputView, ...]:
    return tuple(
        project_queued_user_input(item, waiting_on_run_id=session.active_run_id)
        for item in inputs
        if item.source == "user"
    )


def project_queued_user_input(
    item: QueuedInput, *, waiting_on_run_id: str | None
) -> QueuedUserInputView:
    return QueuedUserInputView(
        queue_id=item.queue_id,
        prompt=item.prompt,
        mode=item.mode,
        queued_at=item.queued_at,
        waiting_on_run_id=waiting_on_run_id,
        skills=tuple(skill.reference() for skill in item.skill_activations),
        attachments=item.attachments,
        resource_refs=item.resource_refs,
    )


def same_skill_selections(
    accepted: Sequence[SkillActivationContent],
    proposed: Sequence[InputSkillReference | SkillActivationContent],
) -> bool:
    if len(accepted) != len(proposed):
        return False
    for saved, ref in zip(accepted, proposed, strict=True):
        if isinstance(ref, SkillActivationContent):
            ref = ref.original_selection or ref.reference()
        # Older receipts recorded the resolved document, without the submitted selector.
        if saved.package is None and ref.package is None and ref.location is None:
            same_target = saved.name == ref.name
        else:
            same_target = (saved.original_selection or saved.reference()).identity == ref.identity
        if not same_target or (saved.text_offset, saved.order) != (ref.text_offset, ref.order):
            return False
    return True


def same_input_submission(accepted: InputRecord, proposed: InputRecord) -> bool:
    """Compare the submitted input, independent of its later execution bindings."""
    first, second = accepted.item, proposed.item
    fields = (
        "prompt",
        "mode",
        "history_bound",
        "title",
        "resource_refs",
        "attachments",
        "source_history",
        "source",
        "role",
        "semantic_tag",
        "semantic_attributes",
        "host_source_id",
        "delegation_id",
        "plugin_id",
        "contribution_id",
    )
    return (
        accepted.replaces_message_id == proposed.replaces_message_id
        and all(getattr(first, name) == getattr(second, name) for name in fields)
        and (first.driver.driver_id if first.driver else None)
        == (second.driver.driver_id if second.driver else None)
        and same_skill_selections(first.skill_activations, second.skill_activations)
    )


def queued_plugin_batch(
    session: SessionRecord,
    batch: AttributedSessionInputBatch,
    *,
    driver: RunDriverBinding | None,
    caused_by_run_id: str | None,
) -> tuple[QueuedInput, ...]:
    batch_id = new_id("batch")
    return tuple(
        QueuedInput(
            history_epoch=session.history_epoch,
            queue_id=new_id("queued"),
            prompt=item.prompt,
            driver=driver,
            mode=item.mode,
            title=item.title,
            queued_at=utc_now(),
            source="plugin",
            role=item.role,
            semantic_tag=item.semantic_tag,
            semantic_attributes=item.semantic_attributes,
            batch_id=batch_id,
            batch_index=index,
            batch_size=len(batch.inputs),
            coalesce_key=batch.coalesce_key,
            plugin_id=item.plugin_id,
            contribution_id=item.contribution_id,
            generation_id=item.generation_id,
            execution_contract_hash=item.execution_contract_hash,
            caused_by_run_id=caused_by_run_id,
        )
        for index, item in enumerate(batch.inputs)
    )


def _queued_host_input(
    session: SessionRecord,
    request: HostSessionInput,
    *,
    queue_id: str,
    driver: RunDriverBinding | None = None,
) -> QueuedInput:
    return QueuedInput(
        history_epoch=session.history_epoch,
        history_bound=request.history_epoch is not None,
        queue_id=queue_id,
        prompt=request.prompt,
        driver=driver,
        mode=request.mode,
        title=request.title,
        resource_refs=request.resource_refs,
        queued_at=utc_now(),
        source="host",
        role=request.role,
        semantic_tag=request.semantic_tag,
        semantic_attributes=request.semantic_attributes,
        host_source_id=request.host_source_id,
        caused_by_run_id=session.active_run_id,
    )


def _validate_host_input(existing: QueuedInput, request: HostSessionInput) -> None:
    """Keep a fixed Host input identity bound to its originally accepted request."""
    if (
        existing.host_source_id != request.host_source_id
        or existing.source != "host"
        or existing.prompt != request.prompt
        or existing.title != request.title
        or existing.mode != request.mode
        or existing.resource_refs != request.resource_refs
        or existing.role != request.role
        or existing.semantic_tag != request.semantic_tag
        or existing.semantic_attributes != request.semantic_attributes
        or existing.history_bound != (request.history_epoch is not None)
        or (existing.driver.driver_id if existing.driver else None) != request.driver_id
    ):
        raise ValueError("Host input queue id is already bound to another input")
