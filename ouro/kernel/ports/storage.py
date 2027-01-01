"""Atomic storage operations required by the core."""

from contextlib import AbstractContextManager
from datetime import datetime
from typing import BinaryIO, Protocol, overload

from ouro.kernel.message import ResourceCapture

from ..context import CompactionRecord, LatestRequestView, ModelRequestHeader, RequestSettlement
from ..delegation import DelegationRecord
from ..errors import MissingRecordError
from ..exchange import SessionListing, SessionWindow
from ..message import MessagePage, MessageRecord, ResourceRef, RunResult
from ..run import RunRecord
from ..session import (
    CatalogEntry,
    HistoryEdit,
    InputDisposition,
    InputReceipt,
    ModeMutation,
    QueuedInput,
    SessionDetail,
    SessionFork,
    SessionListQuery,
    SessionMeta,
    SessionMetaPatch,
    SessionModeState,
    SessionSnapshot,
    SessionToolGrant,
    SessionTreeMember,
    SessionTreeQuery,
    SessionUiMeta,
    SessionUiMetaPatch,
    TrashedTree,
    TruncationResult,
)
from ..task import TaskExecution, TaskRecord
from ..tool import ToolBatchView, ToolCallRecord, ToolOutcomeRecord
from ..usage import (
    BilledUsage,
    RunConsumption,
    UsageAuditEvent,
    UsageBreakdown,
    UsageCorrection,
    UsageDimension,
    UsageEntry,
    UsagePage,
    UsageQuery,
    UsageReport,
    UsageSelection,
    UsageSummary,
)

# The caller owns the seekable archive stream.
type SessionBundle = BinaryIO


class ResourceStorePort(Protocol):
    def remove(self, session_id: str, resource_id: str) -> bool: ...
    def put(
        self,
        session_id: str,
        source: BinaryIO,
        *,
        name: str,
        media_type: str,
        prepared: bool = False,
        history_epoch: int | None = None,
    ) -> ResourceRef: ...
    def list(
        self, session_id: str, *, prepared: bool = False, ids: tuple[str, ...] | None = None
    ) -> list[ResourceRef]: ...
    def open(
        self, session_id: str, resource_id: str, *, prepared: bool = False
    ) -> AbstractContextManager[BinaryIO]: ...


class SessionLedgerPort(Protocol):
    """Commit each session mutation in one transaction."""

    def create_session(
        self,
        meta: SessionMeta,
        ui: SessionUiMeta,
        initial_input: QueuedInput | None = None,
        *,
        fork: SessionFork | None = None,
    ) -> SessionSnapshot: ...
    def update_metadata(
        self,
        session_id: str,
        *,
        meta: SessionMetaPatch | None = None,
        ui: SessionUiMetaPatch | None = None,
        generated_for_epoch: int | None = None,
    ) -> SessionSnapshot: ...
    def revoke_tool_grant(self, session_id: str, identity: str) -> bool: ...
    def trash_tree(
        self, session_id: str, confirmed: tuple[str, ...], *, from_catalog: bool = False
    ) -> TrashedTree: ...
    def enqueue_input(
        self,
        session_id: str,
        item: QueuedInput,
        *,
        coalesce_key: str | None = None,
        edit: HistoryEdit | None = None,
    ) -> InputReceipt: ...
    def cancel_queued_input(self, session_id: str, input_id: str) -> bool: ...
    def start_run(
        self,
        session_id: str,
        run: RunRecord,
        *,
        consumed_input_ids: tuple[str, ...],
        messages: tuple[MessageRecord, ...],
        captures: tuple[ResourceCapture, ...] = (),
        queued: bool = False,
        resume_if_pending: bool = False,
    ) -> RunRecord: ...
    def commit_turn_step(
        self,
        session_id: str,
        run: RunRecord,
        *,
        messages: tuple[MessageRecord, ...],
        captures: tuple[ResourceCapture, ...] = (),
        request_header: ModelRequestHeader | RequestSettlement | None = None,
        mode_updates: tuple[ModeMutation, ...] = (),
    ) -> None: ...
    def commit_tool_batch(
        self,
        session_id: str,
        run: RunRecord,
        *,
        calls: tuple[ToolCallRecord, ...],
        outcomes: tuple[ToolOutcomeRecord, ...],
        complete_batch_id: str | None = None,
        tool_grant: SessionToolGrant | None = None,
        messages: tuple[MessageRecord, ...] = (),
        mode_updates: tuple[ModeMutation, ...] = (),
    ) -> None: ...
    def finish_run(
        self,
        session_id: str,
        run: RunRecord,
        *,
        messages: tuple[MessageRecord, ...] = (),
        mode_updates: tuple[ModeMutation, ...] = (),
        next_input: QueuedInput | None = None,
    ) -> None: ...
    def commit_compaction(self, session_id: str, compaction: CompactionRecord) -> None: ...
    def truncate_history(
        self, session_id: str, *, before_message_id: str, expected_last_id: str
    ) -> TruncationResult: ...
    def commit_mode_change(
        self,
        session_id: str,
        mutations: tuple[ModeMutation, ...],
        *,
        expected_epoch: int,
        inputs: tuple[QueuedInput, ...] = (),
        abort_run: str | None = None,
        command_inputs: InputDisposition | None = None,
        request_abort: str | None = None,
    ) -> SessionModeState: ...


class ContextQueryPort(Protocol):
    """Read the effective history and inspect what was sent to the provider."""

    def list_messages(
        self,
        session_id: str,
        *,
        after_seq: int | None = None,
        message_id: str | None = None,
        limit: int = 100,
    ) -> MessagePage: ...
    def get_run(self, session_id: str, run_id: str) -> RunRecord: ...
    def compaction_boundary(self, session_id: str, compaction_id: str) -> tuple[int, str]:
        """Return the covered message sequence and the summary replacing that prefix."""
        ...

    def get_latest_request(
        self, session_id: str, *, include_messages: bool = False
    ) -> LatestRequestView | None: ...
    def get_latest_request_status(self, session_id: str) -> LatestRequestView | None:
        """Read request metrics and settlement without the provider input manifest."""
        ...


class SessionReadPort(Protocol):
    def discover_sessions(
        self, reader: SessionSnapshot, scope: str, needle: str, limit: int, offset: int
    ) -> list[SessionListing]: ...
    def get_session(self, session_id: str) -> SessionDetail: ...
    def session_window(
        self,
        reader_id: str,
        target_id: str,
        *,
        program: tuple[str, str, str] | None = None,
        start_seq: int | None = None,
        end_seq: int | None = None,
        full: bool = False,
    ) -> AbstractContextManager[SessionWindow]: ...


class SessionQueryPort(SessionReadPort, Protocol):
    """Read pages and snapshots without modifying session state."""

    @overload
    def list_sessions(self, query: SessionListQuery) -> list[CatalogEntry]: ...
    @overload
    def list_sessions(self, query: SessionTreeQuery) -> list[SessionTreeMember]: ...
    def list_messages(
        self,
        session_id: str,
        *,
        before_seq: int | None = None,
        after_seq: int | None = None,
        limit: int = 100,
        message_id: str | None = None,
    ) -> MessagePage: ...
    def list_queued_inputs(self, session_id: str) -> list[QueuedInput]: ...
    def input_receipt(self, session_id: str, input_id: str) -> InputReceipt: ...
    def run_result(self, session_id: str, run_id: str) -> RunResult: ...
    def list_runs(self, session_id: str, run_ids: set[str]) -> list[RunRecord]: ...
    @overload
    def get_run(self, session_id: str, run_id: str) -> RunRecord: ...
    @overload
    def get_run(self, session_id: str) -> RunRecord | None:
        """Return the most recent agent execution, if the session has one."""
        ...

    def get_active_tool_batch(
        self, session_id: str, run_id: str, *, include_outcomes: bool = True
    ) -> ToolBatchView | None: ...
    def list_compactions(self, session_id: str) -> list[CompactionRecord]: ...
    def export_session_bundle(self, session_id: str) -> SessionBundle: ...
    def import_session_bundle(self, bundle: SessionBundle) -> SessionMeta: ...


def message_text(query: SessionQueryPort, session_id: str, message_id: str | None) -> str:
    if message_id is None:
        return ""
    messages = query.list_messages(session_id, message_id=message_id, limit=1).messages
    if not messages:
        raise MissingRecordError(message_id)
    return messages[0].text


class DelegationStorePort(Protocol):
    """Persist delegated work and its idempotency keys."""

    def create_delegation(self, record: DelegationRecord) -> DelegationRecord: ...
    def share_resources(self, source: str, target: str, ids: tuple[str, ...]) -> None: ...
    def get_delegation(self, delegation_id: str) -> DelegationRecord: ...
    def list_delegations(
        self, root_session_id: str, *, parent_run_id: str | None = None
    ) -> list[DelegationRecord]: ...
    def pending_delegations(self, root_session_id: str | None) -> list[str]: ...
    def undelivered_followups(self, root_session_id: str | None) -> list[tuple[str, RunRecord]]: ...
    def find_by_idempotency(self, root_session_id: str, key: str) -> DelegationRecord | None: ...
    def update_delegation(
        self, record: DelegationRecord, *, expected_rev: int, delivery: QueuedInput | None = None
    ) -> DelegationRecord: ...


class TaskStorePort(Protocol):
    """Persist scheduled tasks and their execution history."""

    def create_task(self, task: TaskRecord) -> TaskRecord: ...
    def get_task(self, task_id: str) -> TaskRecord: ...
    def list_tasks(self, *, limit: int | None = None, offset: int = 0) -> list[TaskRecord]: ...
    def counts(self) -> dict[str, int]: ...
    def active_execution(self, run_id: str) -> TaskExecution | None: ...
    def save_task(self, task: TaskRecord) -> TaskRecord: ...
    def delete_task(self, task_id: str, *, expected_revision: int | None = None) -> None: ...
    def record_execution(self, execution: TaskExecution) -> None: ...
    def list_executions(self, task_id: str, *, limit: int = 50) -> list[TaskExecution]: ...


class UsageLedgerPort(Protocol):
    """Record provider usage and query billed totals."""

    def tree_consumption(self, parent_run_id: str, *, tokens: bool) -> RunConsumption: ...
    def record_usage(self, entry: UsageEntry) -> None: ...
    def query_run_usage(self, run_id: str) -> UsageSummary: ...
    def query_session_tree_usage(self, root_session_id: str) -> UsageSummary: ...
    def bound_tokens(self, session_id: str, binding: str) -> int | None: ...
    def query_period_usage(self, query: UsageQuery) -> UsageReport: ...
    def summarize(
        self, selection: UsageSelection, group_by: tuple[UsageDimension, ...]
    ) -> UsageBreakdown: ...
    def list_entries(
        self, selection: UsageSelection, limit: int, before: tuple[datetime, str] | None
    ) -> UsagePage[BilledUsage, tuple[datetime, str]]: ...
    def get_entry(self, entry_id: str) -> BilledUsage: ...
    def correct(self, entry_id: str, correction: UsageCorrection) -> BilledUsage: ...
    def reset(self, selection: UsageSelection, note: str) -> UsageSummary: ...
    def audit(self, limit: int, before: int | None) -> UsagePage[UsageAuditEvent, int]: ...


class ToolHistoryPort(Protocol):
    def list_calls(
        self, session_id: str, run_id: str, submission_id: str, *, parent_call_id: str | None = None
    ) -> ToolBatchView: ...

    def outcome_resources(
        self, session_id: str, run_id: str, outcome: ToolOutcomeRecord
    ) -> dict[str, ResourceRef]: ...
