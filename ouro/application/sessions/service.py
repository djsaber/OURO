from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping
from contextlib import ExitStack, closing, suppress
from datetime import datetime
from time import monotonic
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from ouro.application.contracts.base import Diagnostic
from ouro.application.contracts.execution import HostInputReceipt
from ouro.application.contracts.sessions import (
    SessionBranchResult,
    SessionCatalogEntry,
    SessionCatalogQuery,
    SessionCatalogResult,
    SessionContextSnapshot,
    SessionContextStatus,
    SessionDetail,
    SessionExport,
    SessionHistoryAnchor,
    SessionHistoryWindow,
    SessionMessagePage,
    SessionMutationResult,
    SessionObservationBatch,
    SessionObservationSnapshot,
    SessionSummary,
    SessionTrashResult,
    SessionUndoResult,
    SessionView,
)
from ouro.application.inputs.queue import (
    PendingInputs,
    project_pending_user_inputs,
)
from ouro.application.observations.activity import (
    project_batch_activity,
    project_batch_interactions,
)
from ouro.application.observations.drafts import read_draft_events
from ouro.application.observations.facts import read_observation_page
from ouro.application.runs.lifecycle import abort_run_state
from ouro.application.runs.tool_batches import load_tool_batch
from ouro.application.sessions.editing import (
    ConsumePendingInputs,
    ContinueRun,
    continuable_run,
    undo_user_input,
)
from ouro.application.sessions.history import (
    apply_extension_branch_policies,
    branch_input_boundary,
    copy_branch_context,
    copy_branch_messages,
    published_history,
    select_branch_messages,
    select_history_suffix,
)
from ouro.application.sessions.recovery import SessionRecoveryService
from ouro.application.usage import UsageService
from ouro.core.agents import DelegationRecord
from ouro.core.approvals import SESSION_APPROVAL_MODES, SessionApprovalMode
from ouro.core.base import new_id, utc_now
from ouro.core.compaction import CompactionRecord
from ouro.core.context import ContextMetrics
from ouro.core.context_selection import ContextSelection
from ouro.core.context_snapshots import ModelRequestHeader
from ouro.core.errors import (
    PersistenceError,
    SessionBranchError,
    SessionBusyError,
    SessionNotFoundError,
)
from ouro.core.interactions import SESSION_INTERACTION_MODES, SessionInteractionMode
from ouro.core.messages import MessageRecord
from ouro.core.reasoning import ReasoningRequest
from ouro.core.results import RunResult
from ouro.core.session_commits import SessionCommitConflict
from ouro.core.session_observation import SessionObservationPosition
from ouro.core.session_ports import SessionStore
from ouro.core.session_queries import SessionIndexEntry, SessionRemovalEntry
from ouro.core.session_titles import (
    fallback_session_title,
    normalize_session_title,
    with_session_title,
)
from ouro.core.state import ACTIVE_RUN_STATUSES, RunRecord, SessionRecord, SessionTitleSource
from ouro.core.tool_facts import ToolCallFacts

if TYPE_CHECKING:
    from ouro.application.resources import ResourceService

_TITLE_CONTEXT_MESSAGE_LIMIT = 20


class SessionTreeChangedError(SessionBusyError):
    """The proposed removal no longer covers the confirmed sessions."""


def _check_trash_scope(current: tuple[str, ...], expected: tuple[str, ...] | None) -> None:
    if expected is not None and current != expected:
        raise SessionTreeChangedError(
            "Session tree changed during removal. Review the current sessions."
        )


def _removal_scope(
    session_id: str,
    records: Mapping[str, SessionRemovalEntry],
    *,
    include_forks: bool = False,
) -> tuple[str, tuple[str, ...]]:
    requested = records.get(session_id)
    if requested is None:
        raise SessionNotFoundError(f"session not found: {session_id}")
    root_id = session_id
    if requested.session_kind == "subagent" and not include_forks:
        root_id = requested.root_session_id or session_id
        parent_id = requested.parent_session_id
        visited = {session_id}
        while parent_id is not None and parent_id not in visited:
            parent = records.get(parent_id)
            if parent is None:
                break
            if parent.session_kind == "primary":
                root_id = parent.session_id
                break
            visited.add(parent_id)
            parent_id = parent.parent_session_id

    children: dict[str, list[str]] = {}
    for record in records.values():
        owners = [record.context_source_session_id]
        if include_forks or record.session_kind == "subagent":
            owners.append(record.parent_session_id)
            if include_forks or root_id not in records or record.parent_session_id not in records:
                owners.append(record.root_session_id)
        for owner in owners:
            if owner is not None and owner != record.session_id:
                children.setdefault(owner, []).append(record.session_id)

    pending = [root_id, session_id] if root_id != session_id else [root_id]
    scoped: set[str] = set()
    while pending:
        current = pending.pop()
        if current not in scoped:
            scoped.add(current)
            pending.extend(children.get(current, ()))
    # An absent owner can still link siblings. Publish under an existing member's native ID.
    root = root_id if root_id in records else session_id
    return root, tuple(sorted(scoped.intersection(records), key=lambda item: (item != root, item)))


class SessionTitleGenerator(Protocol):
    async def __call__(
        self,
        session: SessionView,
        messages: tuple[MessageRecord, ...],
    ) -> str: ...


@runtime_checkable
class _SourceCatalog(Protocol):
    def read_catalog_for_sources(self, source_ids: frozenset[str]) -> list[SessionIndexEntry]: ...


class SessionService:
    """Application boundary for canonical session commands and catalog queries."""

    def __init__(
        self,
        store: SessionStore,
        *,
        resources: ResourceService | None = None,
        usage_service: UsageService | None = None,
    ) -> None:
        self._store = store
        self._resources = resources
        self._usage = usage_service
        self._recovery = SessionRecoveryService(store, usage_service=usage_service)

    def continuation_target(
        self, session_id: str, run_id: str | None = None
    ) -> ContinueRun | ConsumePendingInputs:
        snapshot = self._recovery.recover_runtime(session_id)
        epoch = snapshot.session.history_epoch
        try:
            run = continuable_run(self._store, snapshot, expected_run_id=run_id)
        except ValueError:
            if run_id is not None or not snapshot.session.pending_input_ids:
                raise
            return ConsumePendingInputs(epoch)
        return ContinueRun(run.run_id, epoch)

    def create(
        self,
        *,
        session_id: str | None = None,
        namespace: str = "default",
        title: str | None = None,
        title_source: SessionTitleSource = "fallback",
        workspace: str | None = None,
        current_model: str | None = None,
        reasoning_request: ReasoningRequest | None = None,
        approval_mode: SessionApprovalMode = "inherit",
        interaction_mode: SessionInteractionMode = "interactive",
    ) -> SessionMutationResult:
        session = SessionRecord(
            session_id=session_id or new_id("ses"),
            namespace=namespace,
            workspace=workspace,
            current_model=current_model,
            reasoning_request=reasoning_request or ReasoningRequest(),
            approval_mode=approval_mode,
            interaction_mode=interaction_mode,
        )
        session = with_session_title(session, title, source=title_source)
        self._store.create_session(session)
        return SessionMutationResult(
            session=SessionView.from_record(session),
            diagnostics=self._refresh_index_diagnostics(session.session_id),
        )

    def update_settings(
        self,
        session_id: str,
        changes: Mapping[str, object],
        *,
        validate: Callable[[SessionRecord], None] | None = None,
    ) -> SessionRecord:
        """Update request-bound Session settings without contending for Run ownership."""

        with self._store.session_mutation(session_id):
            session = self._store.load_session_record(session_id)
            if validate is not None:
                validate(session)
            now = utc_now()
            updated = session.model_copy(
                update={
                    **changes,
                    "updated_at": now,
                    "last_activity_at": now,
                }
            )
            self._store.save_session(updated)
        self._store.refresh_catalog(session_id)
        return updated

    def view(self, session_id: str) -> SessionView:
        """Read Session identity and settings without history or recovery."""

        return SessionView.from_record(self._load_session_record(session_id))

    def open(self, session_id: str, *, recover: bool = True) -> SessionDetail:
        session = self._load_session_record(session_id)
        if recover and (
            session.active_run_id is not None
            or session.status in {"running", "waiting_approval", "waiting_user"}
        ):
            session = self._recovery.recover_runtime(session_id).session
        recent_run_id = session.active_run_id or session.last_run_id
        recent_run = (
            self._store.load_run(session_id, recent_run_id) if recent_run_id is not None else None
        )
        diagnostics = self._refresh_index_diagnostics(session_id) if recover else ()
        return SessionDetail(
            session=SessionView.from_record(session),
            recent_run=recent_run,
            active_compaction=self._store.load_active_compaction(session_id),
            diagnostics=diagnostics,
        )

    def input_accepted(self, session_id: str, input_id: str) -> bool:
        """Resolve an interrupted Host submission without replaying input or history."""
        try:
            self._store.load_session_record(session_id)
        except FileNotFoundError:
            return False
        return self._store.load_input_state(session_id, input_id) is not None

    def input_result(
        self, receipt: HostInputReceipt, *, check_withdrawal: bool = False
    ) -> RunResult | None:
        """Resolve a consumed input and its Run at one history revision."""
        with self._store.session_read(receipt.session_id):
            if check_withdrawal:
                state = self._store.load_input_state(receipt.session_id, receipt.queue_id)
                if state is not None and state.status in {"cancelled", "withdrawn"}:
                    raise asyncio.CancelledError("Accepted input was cancelled before execution")
            message = self._store.find_queued_input_message(receipt.session_id, receipt.queue_id)
            if message is None or message.run_id is None:
                return None
            return self.run_result(receipt.session_id, message.run_id)

    def run_result(self, session_id: str, run_id: str) -> RunResult:
        """Read one durable Run without exposing SessionStore to Hosts."""

        with self._store.session_read(session_id):
            session = self._store.load_session_record(session_id)
            run = self.run_record(session_id, run_id)
            decision = run.metadata.get("invocation_result", {})
            end = decision.get("ended_at")
            previous_end = datetime.fromisoformat(end) if end else None
            current = previous_end is not None and previous_end == run.ended_at
            text = ""
            if not current or decision["has_text"]:
                response = self._store.find_last_assistant_message(session_id, run_id)
                if (
                    response
                    and not response.tool_calls
                    and (current or previous_end is None or response.created_at > previous_end)
                ):
                    text = response.text_content
            had_tool_error = (
                decision["had_tool_error"]
                if current
                else self._store.run_has_tool_error(
                    session_id, run_id, after_revision=decision.get("through_revision", -1)
                )
            )
        return RunResult(
            session=session,
            run=run,
            final_text=text,
            had_tool_error=had_tool_error,
            error_code=run.error_code,
            usage=self._usage.run_values(session_id, run_id) if self._usage is not None else None,
        )

    def run_record(self, session_id: str, run_id: str) -> RunRecord:
        """Read exact durable Run facts without loading message history."""

        try:
            return self._store.load_run(session_id, run_id)
        except FileNotFoundError as exc:
            raise PersistenceError(f"Run not found: {run_id} in Session {session_id}") from exc

    def run_history(self, session_id: str) -> tuple[RunRecord, ...]:
        """Read lightweight durable Run facts without loading message history."""

        self._load_session_record(session_id)
        return tuple(self._store.load_runs(session_id))

    def context_status(self, session_id: str) -> SessionContextStatus | None:
        self._load_session_record(session_id)
        record = self._store.load_latest_context_header(session_id)
        return self.project_context_status(record) if record is not None else None

    def project_context_status(self, record: ModelRequestHeader) -> SessionContextStatus:
        usage = (
            self._usage.request_usage(record)
            if self._usage is not None and record.usage_entry_id is not None
            else None
        )
        return SessionContextStatus.from_record(record, usage=usage)

    def effective_context_metrics(self, session_id: str) -> ContextMetrics | None:
        """Return the newest effective context estimate, including manual compaction.

        A context snapshot records an actual provider request. Manual compaction
        does not issue one, so its durable post-compaction projection is a
        separate fact and supersedes an older request estimate until the next
        model request is prepared.
        """

        self._load_session_record(session_id)
        latest = self._store.load_latest_context_header(session_id)
        active = self._store.load_active_compaction(session_id)
        if active is not None and active.context_metrics_after is not None:
            if latest is None or active.created_at > latest.prepared_at:
                return active.context_metrics_after
        return latest.metrics if latest is not None else None

    def compactions(self, session_id: str) -> tuple[CompactionRecord, ...]:
        """Read durable compaction boundaries without loading message history."""

        self._load_session_record(session_id)
        return tuple(self._store.load_compactions(session_id))

    def summaries(self, session_id: str) -> tuple[SessionSummary, ...]:
        """Read all retained summaries in persistence order, without running recovery.

        Summary text and the active pointer share one snapshot boundary. Querying
        history requires neither a model nor loading message bodies.
        """

        with self._store.session_read(session_id):
            session = self._load_session_record(session_id)
            compactions = self._store.load_compactions(session_id)
        active_id = session.context_selection.compaction_id
        if active_id is not None and not any(
            item.compaction_id == active_id for item in compactions
        ):
            raise PersistenceError(
                f"session {session_id} references missing compaction {active_id}"
            )
        return tuple(
            SessionSummary(
                session_id=session_id,
                compaction_id=item.compaction_id,
                created_at=item.created_at,
                trigger=item.trigger,
                summary=item.summary,
                active=item.compaction_id == active_id,
            )
            for item in compactions
        )

    def context(
        self, session_id: str, *, include_response: bool = False
    ) -> SessionContextSnapshot | None:
        """Read the latest request input and, when requested, its completed assistant reply."""
        with self._store.session_read(session_id):
            self._load_session_record(session_id)
            record = self._store.load_latest_context(session_id)
            if record is None:
                return None
            response = None
            if include_response and record.response_message_id is not None:
                message = self._store.load_message(session_id, record.response_message_id)
                if not message.metadata.get("incomplete"):
                    response = message
        return SessionContextSnapshot(
            status=self.project_context_status(record),
            provider_context=record.provider_context,
            response=response,
        )

    def set_context_selection(
        self, session_id: str, selection: ContextSelection
    ) -> SessionMutationResult:
        """Choose retained history and media for the next request, preserving the last one."""
        return self._update_session(session_id, context_selection=selection)

    def export(self, session_id: str) -> SessionExport:
        try:
            snapshot = self._store.load_session(session_id)
        except FileNotFoundError as exc:
            raise SessionNotFoundError(f"session not found: {session_id}") from exc
        return SessionExport(
            session=snapshot.session,
            messages=tuple(snapshot.messages),
            runs=tuple(snapshot.runs),
            compactions=tuple(snapshot.compactions),
            extension_states=tuple(snapshot.extension_states),
            harness_versions=tuple(snapshot.harness_versions),
        )

    def history_window(
        self,
        session_id: str,
        *,
        limit: int = 200,
        before: int | None = None,
        history_epoch: int | None = None,
        anchor: SessionHistoryAnchor | None = None,
    ) -> SessionHistoryWindow:
        """Read a recent complete-frame window, or continue within the same epoch.

        A changed epoch returns its identity and no page. The observer supplies
        the replacement snapshot; callers must never apply an old cursor to it.
        """
        if limit < 1:
            raise ValueError("history window limit must be positive")
        if before is not None and history_epoch is None:
            raise ValueError("a history cursor requires its history epoch")
        with self._store.session_read(session_id):
            session = self._load_session_record(session_id)
            if history_epoch is not None and history_epoch != session.history_epoch:
                return SessionHistoryWindow(
                    session_id=session_id, history_epoch=session.history_epoch
                )
            return self._read_history_window(session, limit=limit, before=before, anchor=anchor)

    def _read_history_window(
        self,
        session: SessionRecord,
        *,
        limit: int,
        before: int | None = None,
        anchor: SessionHistoryAnchor | None = None,
    ) -> SessionHistoryWindow:
        """Use the caller's Session head and open read transaction for the entire window."""
        session_id = session.session_id
        if before is None and anchor is not None and anchor.history_epoch == session.history_epoch:
            limit = max(limit, session.message_count - anchor.first_sequence + 1)
        with closing(self._store.iter_messages_before(session_id, before=before)) as records:
            messages, cursor = select_history_suffix(records, limit=limit)
        run_ids = dict.fromkeys(message.run_id for message in messages if message.run_id)
        return SessionHistoryWindow(
            session_id=session_id,
            history_epoch=session.history_epoch,
            messages=messages,
            runs=tuple(self._store.load_run(session_id, run_id) for run_id in run_ids),
            compactions=tuple(
                self._store.load_compactions_in_range(
                    session_id,
                    first_sequence=messages[0].sequence,
                    last_sequence=messages[-1].sequence,
                )
            )
            if messages
            else (),
            before_cursor=cursor,
        )

    def observation_snapshot(
        self,
        session_id: str,
        *,
        history_limit: int | None = None,
        history_anchor: SessionHistoryAnchor | None = None,
    ) -> SessionObservationSnapshot:
        """Read a canonical snapshot and observation position under one store boundary.

        Messages own published output. Current Draft, Call states and request
        headers restore live content and interactions without replaying Run history.
        """

        try:
            with self._store.session_read(session_id):
                if history_limit is None:
                    snapshot = self._store.load_session_observation(session_id)
                    session = snapshot.session
                    messages = tuple(snapshot.messages)
                    runs = tuple(snapshot.runs)
                    compactions = tuple(snapshot.compactions)
                    active = snapshot.active_compaction
                    before_cursor = None
                else:
                    session = self._load_session_record(session_id)
                    if history_limit < 1:
                        raise ValueError("history window limit must be positive")
                    window = self._read_history_window(
                        session, limit=history_limit, anchor=history_anchor
                    )
                    messages, runs, compactions = window.messages, window.runs, window.compactions
                    recent_run_id = session.active_run_id or session.last_run_id
                    if recent_run_id and not any(run.run_id == recent_run_id for run in runs):
                        runs = (*runs, self._store.load_run(session_id, recent_run_id))
                    active_id = session.context_selection.compaction_id
                    active = (
                        self._store.load_compaction(session_id, active_id) if active_id else None
                    )
                    before_cursor = window.before_cursor
                position_revision = self._store.observation_revision(session_id)
                context = self._store.load_latest_context_header(session_id)
                events = read_draft_events(
                    self._store.load_response_draft,
                    session_id,
                    sequence=0,
                    header=context,
                    history_epoch=session.history_epoch,
                )
                queued_inputs = project_pending_user_inputs(
                    session, PendingInputs(self._store).eligible_session(session)
                )
                recent_run_id = session.active_run_id or session.last_run_id
                recent_run = next((run for run in runs if run.run_id == recent_run_id), None)
                if recent_run is not None and recent_run.history_epoch != session.history_epoch:
                    recent_run = None
                batch = load_tool_batch(self._store, recent_run) if recent_run is not None else None
                active_tool_calls = project_batch_activity(batch)
                pending_interactions = project_batch_interactions(recent_run, batch)
                current_request = context
                if (
                    recent_run is not None
                    and recent_run.current_request_id is not None
                    and (context is None or context.context_id != recent_run.current_request_id)
                ):
                    current_request = self._store.load_request_header(
                        session_id, recent_run.current_request_id
                    )
        except FileNotFoundError as exc:
            raise SessionNotFoundError(f"session not found: {session_id}") from exc
        metrics = context.metrics if context is not None else None
        if active is not None and active.context_metrics_after is not None:
            if context is None or active.created_at > context.prepared_at:
                metrics = active.context_metrics_after
        return SessionObservationSnapshot(
            session=SessionView.from_record(session),
            queued_inputs=queued_inputs,
            messages=messages,
            events=events,
            runs=runs,
            compactions=compactions,
            position=SessionObservationPosition(
                revision=position_revision,
                message_sequence=session.message_count,
                draft=events[-1].stream if events else None,
            ),
            context_status=self.project_context_status(context) if context else None,
            effective_context_metrics=metrics,
            history_before_cursor=before_cursor,
            active_tool_calls=active_tool_calls,
            pending_interactions=pending_interactions,
            current_request=current_request,
        )

    def message_page(
        self,
        session_id: str,
        *,
        cursor: int = 0,
        limit: int = 100,
    ) -> SessionMessagePage:
        with self._store.session_read(session_id):
            messages, next_cursor = self._store.load_messages_page(
                session_id,
                cursor=cursor,
                limit=limit,
            )
            return SessionMessagePage(
                session_id=session_id,
                history_epoch=self._store.load_session_record(session_id).history_epoch,
                messages=tuple(messages),
                next_cursor=next_cursor,
            )

    def observation_changes(
        self,
        session_id: str,
        *,
        after: SessionObservationPosition,
        history_epoch: int,
        limit: int,
    ) -> tuple[SessionObservationBatch, bool]:
        return read_observation_page(
            self._store,
            session_id,
            after=after,
            history_epoch=history_epoch,
            limit=limit,
            context_status=self.project_context_status,
        )

    def message(self, session_id: str, message_id: str) -> MessageRecord:
        """Read one canonical message by its stable event-facing identity."""

        return self._store.load_message(session_id, message_id)

    def messages_at_history(
        self, session_id: str, message_ids: tuple[str, ...], *, history_epoch: int
    ) -> SessionMessagePage:
        """Resolve event references only within their observed canonical history."""
        with self._store.session_read(session_id):
            session = self._store.load_session_record(session_id)
            return SessionMessagePage(
                session_id=session_id,
                history_epoch=session.history_epoch,
                messages=(
                    tuple(
                        self._store.load_message(session_id, identity) for identity in message_ids
                    )
                    if session.history_epoch == history_epoch
                    else ()
                ),
            )

    def catalog(self, query: SessionCatalogQuery | None = None) -> SessionCatalogResult:
        if query and query.context_source_session_ids and isinstance(self._store, _SourceCatalog):
            entries = self._store.read_catalog_for_sources(query.context_source_session_ids)
        else:
            entries = self._store.read_catalog().sessions
        if query is not None:
            entries = _filter_entries(entries, query)
        return SessionCatalogResult(
            entries=tuple(
                SessionCatalogEntry.model_validate(entry.model_dump()) for entry in entries
            ),
        )

    def rename(self, session_id: str, title: str) -> SessionMutationResult:
        return self._update_session(
            session_id,
            transform=lambda current: with_session_title(current, title, source="user"),
        )

    def set_archived(self, session_id: str, archived: bool) -> SessionMutationResult:
        def archive(current: SessionRecord) -> SessionRecord:
            if archived and current.session_kind == "primary":
                active = self._active_or_unresolved_agent_descendants(
                    self._store.list_delegations(current.agent_root_session_id)
                )
                if active:
                    identities = ", ".join(relation.delegation_id for relation in active[:4])
                    suffix = ", ..." if len(active) > 4 else ""
                    raise SessionBusyError(
                        f"cannot archive root Session {session_id}; "
                        f"{len(active)} active or unresolved Agent descendant(s) are in scope "
                        f"({identities}{suffix})"
                    )
            return current.model_copy(update={"archived": archived})

        return self._update_session(session_id, transform=archive)

    def set_pinned(self, session_id: str, pinned: bool) -> SessionMutationResult:
        return self._update_session(session_id, pinned=pinned)

    def set_tags(self, session_id: str, tags: Iterable[str]) -> SessionMutationResult:
        normalized = sorted({tag.strip() for tag in tags if tag.strip()})
        return self._update_session(session_id, tags=normalized)

    def set_approval_mode(
        self,
        session_id: str,
        approval_mode: SessionApprovalMode,
    ) -> SessionMutationResult:
        if approval_mode not in SESSION_APPROVAL_MODES:
            raise ValueError(f"invalid session approval mode: {approval_mode}")
        return self._update_session(session_id, approval_mode=approval_mode)

    def set_interaction_mode(
        self,
        session_id: str,
        interaction_mode: SessionInteractionMode,
    ) -> SessionMutationResult:
        if interaction_mode not in SESSION_INTERACTION_MODES:
            raise ValueError(f"invalid session interaction mode: {interaction_mode}")
        return self._update_session(session_id, interaction_mode=interaction_mode)

    def set_policies(
        self,
        session_id: str,
        *,
        approval_mode: SessionApprovalMode,
        interaction_mode: SessionInteractionMode,
    ) -> SessionMutationResult:
        """Persist the approval and interaction policy pair atomically."""

        if approval_mode not in SESSION_APPROVAL_MODES:
            raise ValueError(f"invalid session approval mode: {approval_mode}")
        if interaction_mode not in SESSION_INTERACTION_MODES:
            raise ValueError(f"invalid session interaction mode: {interaction_mode}")
        return self._update_session(
            session_id,
            approval_mode=approval_mode,
            interaction_mode=interaction_mode,
        )

    def set_reasoning_request(
        self,
        session_id: str,
        reasoning_request: ReasoningRequest,
    ) -> SessionMutationResult:
        """Persist endpoint-neutral reasoning intent after application validation."""

        return self._update_session(session_id, reasoning_request=reasoning_request)

    def set_afk_mode(self, session_id: str, *, enabled: bool) -> SessionMutationResult:
        """Apply the AFK policy preset atomically to an idle Session."""

        return self.set_policies(
            session_id,
            approval_mode="auto" if enabled else "inherit",
            interaction_mode="unattended" if enabled else "interactive",
        )

    async def generate_title(
        self,
        session_id: str,
        generator: SessionTitleGenerator,
    ) -> SessionMutationResult:
        session = self._load_session_record(session_id)
        if session.title_source == "user":
            return SessionMutationResult(session=SessionView.from_record(session))
        messages, _ = self._store.load_messages_page(
            session_id, cursor=0, limit=_TITLE_CONTEXT_MESSAGE_LIMIT
        )
        try:
            generated = await generator(
                SessionView.from_record(session),
                tuple(messages),
            )
            title = normalize_session_title(generated)
        except Exception as exc:  # noqa: BLE001 - optional title provider isolation boundary
            return SessionMutationResult(
                session=SessionView.from_record(self._load_session_record(session_id)),
                diagnostics=(
                    Diagnostic(
                        code="session_title_generation_failed",
                        severity="warning",
                        component="sessions.title",
                        message=f"title generator failed ({type(exc).__name__})",
                        session_id=session_id,
                        recoverable=True,
                        suggested_action="Retry title generation or rename the session manually.",
                    ),
                ),
            )

        def apply_title(current: SessionRecord) -> SessionRecord:
            if current.title_source == "user":
                return current
            if current.history_epoch != session.history_epoch:
                raise SessionCommitConflict("Session history changed during title generation")
            return with_session_title(current, title, source="generated")

        try:
            return self._update_session(session_id, transform=apply_title)
        except (SessionBusyError, SessionCommitConflict) as exc:
            latest = self._load_session_record(session_id)
            return SessionMutationResult(
                session=SessionView.from_record(latest),
                diagnostics=(
                    Diagnostic(
                        code="session_title_update_deferred",
                        severity="info",
                        component="sessions.title",
                        message=str(exc),
                        session_id=session_id,
                        recoverable=True,
                        suggested_action="Retry with current history after the run settles.",
                    ),
                ),
            )

    def trash_scope(self, session_id: str) -> tuple[str, tuple[str, ...]]:
        return _removal_scope(session_id, self._store.list_removal_entries())

    async def stop_and_trash(
        self,
        session_id: str,
        *,
        confirmed_session_ids: tuple[str, ...] | None = None,
        timeout_seconds: float = 10.0,
    ) -> SessionTrashResult:
        """Cooperatively stop live Runs in one Session tree, then trash it atomically."""

        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        records = self._store.list_removal_entries()
        root_id, members = _removal_scope(session_id, records)
        _check_trash_scope(members, confirmed_session_ids)
        live_records = [
            records[identity]
            for identity in reversed(members)
            if self._store.is_session_locked(identity)
        ]
        for record in live_records:
            # An unreadable or already finished Run can still release its execution lock.
            with suppress(PersistenceError, FileNotFoundError, ValueError):
                abort_run_state(
                    self._store,
                    session_id=record.session_id,
                    run_id=record.active_run_id,
                    reason="Session tree removal requested",
                )
        deadline = monotonic() + timeout_seconds
        while live_records:
            live_records = [
                record
                for record in live_records
                if self._store.is_session_locked(record.session_id)
            ]
            if not live_records:
                break
            if monotonic() >= deadline:
                identities = ", ".join(record.session_id for record in live_records)
                raise SessionBusyError(
                    f"timed out waiting for live Session Runs to stop before removal: {identities}"
                )
            await asyncio.sleep(0.05)
        return self._trash_tree(session_id, root_id, members)

    def trash(
        self, session_id: str, *, confirmed_session_ids: tuple[str, ...] | None = None
    ) -> SessionTrashResult:
        root_id, members = self.trash_scope(session_id)
        _check_trash_scope(members, confirmed_session_ids)
        return self._trash_tree(session_id, root_id, members)

    def trash_from_catalog(self, session_id: str) -> SessionTrashResult:
        """Remove the selected tree, including its primary forks."""
        root_id, members = _removal_scope(
            session_id, self._store.list_removal_entries(from_catalog=True), include_forks=True
        )
        return self._trash_tree(session_id, root_id, members, from_catalog=True)

    def _trash_tree(
        self,
        session_id: str,
        root_id: str,
        session_ids: tuple[str, ...],
        *,
        from_catalog: bool = False,
    ) -> SessionTrashResult:
        diagnostics: list[Diagnostic] = []
        unfinished: list[str] = []

        with ExitStack() as locks:
            lock_owner = new_id("trash_tree")

            def acquire(identity: str) -> bool:
                lock = self._store.acquire_session_lock(identity, lock_owner)
                if lock is None:
                    return False
                locks.callback(lock.release)
                return True

            busy = [identity for identity in session_ids if not acquire(identity)]

            def validate_publication() -> None:
                # Short commands release ownership before leaving the mutation boundary.
                for identity in busy:
                    if not acquire(identity):
                        raise SessionBusyError(
                            f"cannot remove Session tree while a live runtime owns {identity}"
                        )
                entries = self._store.list_removal_entries(from_catalog=from_catalog)
                _, current = _removal_scope(session_id, entries, include_forks=from_catalog)
                _check_trash_scope(current, session_ids)
                if not from_catalog:
                    unfinished.extend(
                        identity
                        for identity in current
                        if entries[identity].active_run_id is not None
                        or entries[identity].status
                        in {"running", "active", "waiting_approval", "waiting_user"}
                    )

            trash_id = self._store.trash_session_tree(
                root_id,
                session_ids,
                validate_scope=validate_publication,
                on_catalog_error=lambda error: diagnostics.extend(
                    self._catalog_diagnostics(root_id, error)
                ),
            )

        if unfinished:
            diagnostics.append(
                Diagnostic(
                    code="unfinished_session_tree_trashed",
                    severity="warning",
                    component="sessions.lifecycle",
                    message="Unfinished durable runs were discarded with the removed Session tree.",
                    session_id=root_id,
                    recoverable=False,
                    metadata={"session_ids": unfinished},
                )
            )
        return SessionTrashResult(
            session_id=root_id,
            trash_id=trash_id,
            session_ids=session_ids,
            diagnostics=tuple(diagnostics),
        )

    def _active_or_unresolved_agent_descendants(
        self,
        relations: Iterable[DelegationRecord],
    ) -> list[DelegationRecord]:
        active: list[DelegationRecord] = []
        for relation in relations:
            if relation.child_session_id is None or relation.current_child_run_id is None:
                if relation.spawn_state != "failed":
                    active.append(relation)
                continue
            try:
                run = self._store.load_run(
                    relation.child_session_id,
                    relation.current_child_run_id,
                )
            except FileNotFoundError:
                if relation.spawn_state != "failed":
                    active.append(relation)
                continue
            if run.status in ACTIVE_RUN_STATUSES:
                active.append(relation)
        return active

    def undo(
        self, session_id: str, *, message_id: str | None = None, queue_id: str | None = None
    ) -> SessionUndoResult:
        """Cancel or withdraw one directly submitted input and return its complete editor data."""
        return undo_user_input(self._store, session_id, message_id=message_id, queue_id=queue_id)

    def branch(
        self,
        source_session_id: str,
        message_id: str | None,
        *,
        before_input: bool = False,
    ) -> SessionBranchResult:
        """Fork through a message, or before its complete input while copying draft uploads."""

        with self._store.session_mutation(source_session_id):
            lock = self._store.acquire_session_lock(source_session_id, new_id("branch"))
            if lock is None:
                raise SessionBusyError(
                    f"cannot branch Session while a live Run owns it: {source_session_id}"
                )
            try:
                source = self._load_session_record(source_session_id)
                if (
                    source.active_run_id is not None
                    or source.status in {"running", "waiting_approval", "waiting_user"}
                    or any(
                        run.status in ACTIVE_RUN_STATUSES
                        and run.history_epoch == source.history_epoch
                        for run in self._store.load_runs(source_session_id)
                    )
                ):
                    raise SessionBusyError(
                        f"cannot branch Session while it has an active Run: {source_session_id}"
                    )
                messages = self._load_messages(source_session_id)
                resource_refs: tuple[str, ...] = ()
                if before_input:
                    message_id, resource_refs = branch_input_boundary(messages, message_id)
                selected, point = select_branch_messages(messages, message_id)
                return self._copy_branch(
                    source, messages, selected, source_message=point, resource_refs=resource_refs
                )
            finally:
                lock.release()

    def create_side_conversation(
        self, source_session_id: str, question: str | None = None
    ) -> SessionBranchResult:
        title = fallback_session_title(question) if question is not None else None
        if question is not None and title is None:
            raise ValueError("A supplied side conversation question cannot be blank")
        with self._store.session_mutation(source_session_id):
            source = self._load_session_record(source_session_id)
            if source.session_kind != "primary":
                raise SessionBranchError("A side conversation requires a writable source session")
            messages = self._load_messages(source_session_id)
            selected, _ = published_history(self._store, source, messages)
            return self._copy_branch(
                source, messages, selected, side_conversation=True, side_title=title
            )

    def _copy_branch(
        self,
        source: SessionRecord,
        messages: list[MessageRecord],
        selected_messages: list[MessageRecord],
        *,
        source_message: MessageRecord | None = None,
        resource_refs: tuple[str, ...] = (),
        side_conversation: bool = False,
        side_title: str | None = None,
    ) -> SessionBranchResult:
        """Copy the selected history and its dependencies under the source mutation lock."""
        source_session_id = source.session_id
        source_end = selected_messages[-1] if selected_messages else None
        end_sequence = source_end.sequence if source_end else 0
        head_version = (
            source.harness_version
            if end_sequence == len(messages)
            else messages[end_sequence].before_harness_version
        )
        if head_version is None:
            raise SessionBranchError("branch point predates the recorded Harness baseline")
        version_ids = {source.harness_version, head_version} | {
            message.before_harness_version
            for message in selected_messages
            if message.before_harness_version is not None
        }
        versions = [
            self._store.load_harness(source_session_id, identity)
            for identity in sorted(version_ids)
        ]

        now = utc_now()
        branch = SessionRecord(
            namespace=source.namespace,
            title=source.title,
            title_source=source.title_source,
            created_at=now,
            updated_at=now,
            last_activity_at=now,
            workspace=source.workspace,
            current_model=source.current_model,
            reasoning_request=source.reasoning_request,
            approval_mode=source.approval_mode,
            interaction_mode=source.interaction_mode,
            tags=list(source.tags),
        )
        selected_messages, versions, version_ids_map = apply_extension_branch_policies(
            selected_messages,
            source_message.message_id if source_message else None,
            versions,
            branch.session_id,
        )
        if side_conversation:
            source_message = selected_messages[-1] if selected_messages else None
            branch = with_session_title(branch, side_title)
            branch.context_source_session_id = source_session_id
            branch.metadata = {
                "source_history_epoch": source.history_epoch,
                "source_boundary": {
                    "sequence": source_end.sequence,
                    "message_id": source_end.message_id,
                }
                if source_end
                else None,
            }
        else:
            branch.root_session_id = source.root_session_id or source.session_id
            branch.parent_session_id = source_session_id
        if source_message is not None:
            branch.forked_from_message_id = source_message.message_id
            branch.forked_from_run_id = source_message.run_id
        resource_ids = list(
            dict.fromkeys(
                [
                    resource_id
                    for message in selected_messages
                    for resource_id in message.referenced_resource_ids
                ]
                + list(resource_refs)
            )
        )
        copied_messages, message_id_map = copy_branch_messages(
            branch.session_id,
            selected_messages,
        )
        copied_inputs = []
        copied_input_states = []
        selected_ids = {message.message_id for message in selected_messages}
        input_ids = dict.fromkeys(
            identity for message in selected_messages if (identity := message.input_id) is not None
        )
        for identity in input_ids:
            record = self._store.load_input(source_session_id, identity)
            if record is None:
                raise SessionBranchError("selected history references a missing input fact")
            state = self._store.load_input_state(source_session_id, identity)
            if state is None or state.status not in {"consumed", "withdrawn"}:
                raise SessionBranchError("selected history has no consumed input fact")
            copied_inputs.append(record.model_copy(update={"session_id": branch.session_id}))
            resource_ids.extend(record.item.resource_refs)
            copied_input_states.append(
                state.model_copy(
                    update={
                        "session_id": branch.session_id,
                        "status": "consumed",
                        "message_ids": tuple(
                            message_id_map[value]
                            for value in state.message_ids
                            if value in selected_ids
                        ),
                    }
                )
            )
        copied_calls = []
        copied_starts = []
        copied_outcomes = []
        call_attempts = {
            identity: 0 for message in selected_messages for identity in message.referenced_call_ids
        }
        for message in selected_messages:
            reference = message.outcome_ref
            if reference is not None and reference.outcome_attempt is not None:
                call_attempts[reference.identity] = max(
                    call_attempts[reference.identity], reference.outcome_attempt
                )
        for call_identity, referenced_attempt in call_attempts.items():
            call = self._store.load_tool_call(source_session_id, call_identity)
            if call is None:
                raise SessionBranchError("selected history references a missing Call")
            copied_calls.append(call.model_copy(update={"session_id": branch.session_id}))
            call_state = self._store.load_tool_call_state(source_session_id, call_identity)
            last_attempt = max(
                call_state.attempt if call_state is not None else 0, referenced_attempt
            )
            for attempt in range(1, last_attempt + 1):
                start = self._store.load_tool_call_start(source_session_id, call_identity, attempt)
                if start is None:
                    raise SessionBranchError("selected Call is missing a started fact")
                copied_starts.append(start.model_copy(update={"session_id": branch.session_id}))
            for attempt in range(last_attempt + 1):
                outcome = self._store.load_tool_outcome(source_session_id, call_identity, attempt)
                if outcome is not None:
                    copied_outcomes.append(
                        outcome.as_fact().model_copy(update={"session_id": branch.session_id})
                    )
                    resource_ids.extend(outcome.value.referenced_resource_ids)
        resource_ids = list(dict.fromkeys(resource_ids))
        if resource_ids and self._resources is None:
            raise SessionBranchError(
                "branch contains resource references; ResourceService must copy their records "
                "before this branch can be published"
            )
        resource_references = (
            self._resources.branch_references(source_session_id, resource_ids)
            if self._resources is not None
            else []
        )
        if self._resources is not None:
            copied_messages = self._resources.rebind_input_paths(
                copied_messages, resource_references
            )
        for message in copied_messages:
            if message.before_harness_version is not None:
                message.before_harness_version = version_ids_map[message.before_harness_version]
        branch.harness_version = version_ids_map[head_version]
        reachable = {branch.harness_version} | {
            message.before_harness_version
            for message in copied_messages
            if message.before_harness_version is not None
        }
        versions = [version for version in versions if version.version_id in reachable]
        branch.controls = next(
            version.state.controls
            for version in versions
            if version.version_id == branch.harness_version
        )

        selection, copied_compactions = copy_branch_context(
            branch.session_id,
            messages,
            copied_messages,
            self._store.load_compactions(source_session_id),
            source.context_selection,
            message_id_map,
            source_end_sequence=end_sequence,
        )
        branch = branch.model_copy(
            update={
                "last_message_id": copied_messages[-1].message_id if copied_messages else None,
                "message_count": len(copied_messages),
                "context_selection": selection,
            }
        )
        self._store.create_session_snapshot(
            branch,
            copied_messages,
            resource_references=resource_references,
            harness_versions=versions,
            compactions=copied_compactions,
            inputs=tuple(copied_inputs),
            input_states=tuple(copied_input_states),
            tool_facts=ToolCallFacts(
                calls=tuple(copied_calls),
                starts=tuple(copied_starts),
                outcomes=tuple(copied_outcomes),
            ),
            resource_contents=self._resources.contents_for(source_session_id, resource_references)
            if self._resources is not None
            else (),
        )
        return SessionBranchResult(
            session=SessionView.from_record(branch),
            source_session_id=source_session_id,
            source_message_id=(source_message.message_id if source_message else None),
            message_id_map=message_id_map,
            diagnostics=self._refresh_index_diagnostics(branch.session_id),
        )

    def _update_session(
        self,
        session_id: str,
        *,
        transform: Callable[[SessionRecord], SessionRecord] | None = None,
        **changes: object,
    ) -> SessionMutationResult:
        with self._store.session_mutation(session_id):
            lock = self._store.acquire_session_lock(session_id, new_id("session"))
            if lock is None:
                raise SessionBusyError(f"session already has an active run: {session_id}")
            try:
                current = self._load_session_record(session_id)
                if transform is not None:
                    transformed = transform(current)
                    if transformed is current:
                        return SessionMutationResult(session=SessionView.from_record(current))
                    current = transformed
                now = utc_now()
                updated = current.model_copy(
                    update={
                        **changes,
                        "updated_at": now,
                        "last_activity_at": now,
                    }
                )
                self._store.save_session(updated)
            finally:
                lock.release()
        return SessionMutationResult(
            session=SessionView.from_record(updated),
            diagnostics=self._refresh_index_diagnostics(session_id),
        )

    def _refresh_index_diagnostics(self, session_id: str) -> tuple[Diagnostic, ...]:
        return self._catalog_diagnostics(session_id, self._store.refresh_catalog(session_id))

    @staticmethod
    def _catalog_diagnostics(session_id: str, error: str | None) -> tuple[Diagnostic, ...]:
        if error is None:
            return ()
        return (
            Diagnostic(
                code="session_index_refresh_failed",
                severity="warning",
                component="sessions.catalog",
                message=error,
                session_id=session_id,
                recoverable=True,
                suggested_action="Rebuild the session index.",
            ),
        )

    def _load_messages(self, session_id: str) -> list[MessageRecord]:
        messages: list[MessageRecord] = []
        cursor = 0
        try:
            while True:
                page, next_cursor = self._store.load_messages_page(
                    session_id,
                    cursor=cursor,
                    limit=1000,
                )
                messages.extend(page)
                if next_cursor is None:
                    return messages
                cursor = next_cursor
        except FileNotFoundError as exc:
            raise SessionNotFoundError(f"session not found: {session_id}") from exc

    def _load_session_record(self, session_id: str) -> SessionRecord:
        try:
            return self._store.load_session_record(session_id)
        except FileNotFoundError as exc:
            raise SessionNotFoundError(f"session not found: {session_id}") from exc


def _filter_entries(
    entries: Iterable[SessionIndexEntry],
    query: SessionCatalogQuery,
) -> list[SessionIndexEntry]:
    filtered = [entry for entry in entries if _matches_query(entry, query)]
    if query.sort == "created_desc":
        return sorted(
            filtered,
            key=lambda entry: (entry.created_at, entry.session_id),
            reverse=True,
        )
    if query.sort == "title":
        return sorted(filtered, key=lambda entry: (entry.title.casefold(), entry.session_id))
    return sorted(
        filtered,
        key=lambda entry: (entry.last_activity_at, entry.session_id),
        reverse=True,
    )


def _matches_query(entry: SessionIndexEntry, query: SessionCatalogQuery) -> bool:
    if query.namespace is not None and entry.namespace != query.namespace:
        return False
    if (
        query.context_source_session_ids
        and entry.context_source_session_id not in query.context_source_session_ids
    ):
        return False
    if query.statuses and entry.status not in query.statuses:
        return False
    if query.archived is not None and entry.archived is not query.archived:
        return False
    if query.pinned is not None and entry.pinned is not query.pinned:
        return False
    if query.workspace is not None and entry.workspace != query.workspace:
        return False
    if query.model is not None and entry.current_model != query.model:
        return False
    if query.tags and not query.tags.issubset(entry.tags):
        return False
    if query.health and entry.health not in query.health:
        return False
    if not _inside_range(entry.created_at, query.created_after, query.created_before):
        return False
    if not _inside_range(entry.updated_at, query.updated_after, query.updated_before):
        return False
    if query.text:
        needle = query.text.casefold().strip()
        fields = (
            entry.title,
            entry.last_message_preview,
            entry.workspace or "",
            entry.current_model or "",
            " ".join(entry.tags),
        )
        if needle and not any(needle in field.casefold() for field in fields):
            return False
    return True


def _inside_range(value: datetime, lower: datetime | None, upper: datetime | None) -> bool:
    return (lower is None or value >= lower) and (upper is None or value <= upper)
