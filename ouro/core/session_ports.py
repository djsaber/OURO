from __future__ import annotations

from collections.abc import Callable, Generator, Iterable
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Protocol

from pydantic import Field

from ouro.core.agents import DelegationRecord
from ouro.core.base import OuroModel
from ouro.core.compaction import CompactionRecord
from ouro.core.context_snapshots import (
    ContextSnapshotRecord,
    ModelRequestHeader,
    RequestManifestRecord,
)
from ouro.core.harness import HarnessVersion
from ouro.core.inputs import InputRecord, InputState
from ouro.core.message_frames import MessageTruncation
from ouro.core.message_statistics import RunMessageCounts, RunResultReferences
from ouro.core.messages import MessageFact, MessageRecord
from ouro.core.provider import ProviderRetryNotice
from ouro.core.resources import ResourceRecord, SessionResourceReference
from ouro.core.response_drafts import ResponseDraftChunk, ResponseDraftHead, ResponseDraftPage
from ouro.core.session_commits import SessionCommit, SessionCommitResult
from ouro.core.session_extensions import SessionExtensionStateRecord
from ouro.core.session_facts import SessionFactPage
from ouro.core.session_observation import FactCursor
from ouro.core.session_queries import SessionCatalog, SessionRemovalEntry
from ouro.core.state import RunRecord, RunRequestCounts, SessionRecord
from ouro.core.tool_batches import ToolCallState
from ouro.core.tool_facts import (
    ToolCallFacts,
    ToolCallIdentity,
    ToolCallRecord,
    ToolCallStart,
    ToolOutcomeRecord,
)


class RuntimeSessionSnapshot(OuroModel):
    """Session execution heads and current pending Runs, without historical aggregates."""

    session: SessionRecord
    runs: list[RunRecord] = Field(default_factory=list)

    @property
    def pending_continuation(self) -> RunRecord | None:
        return next(
            (
                run
                for run in self.runs
                if run.history_epoch == self.session.history_epoch and run.has_pending_continuation
            ),
            None,
        )


class SessionHistorySnapshot(RuntimeSessionSnapshot):
    """Explicit complete history shared by inspection and observation views."""

    messages: list[MessageRecord] = Field(default_factory=list)
    compactions: list[CompactionRecord] = Field(default_factory=list)

    @property
    def active_compaction(self) -> CompactionRecord | None:
        active_id = self.session.context_selection.compaction_id
        if active_id is None:
            return None
        for compaction in self.compactions:
            if compaction.compaction_id == active_id:
                return compaction
        return None


class SessionSnapshot(SessionHistorySnapshot):
    """Complete Session view for inspection and export."""

    extension_states: list[SessionExtensionStateRecord] = Field(default_factory=list)
    harness_versions: list[HarnessVersion] = Field(default_factory=list)
    inputs: list[InputRecord] = Field(default_factory=list)
    input_states: list[InputState] = Field(default_factory=list)
    tool_facts: ToolCallFacts = Field(default_factory=ToolCallFacts)
    call_states: tuple[ToolCallState, ...] = ()
    request_headers: list[ModelRequestHeader] = Field(default_factory=list)
    latest_manifest: RequestManifestRecord | None = None


class SessionLock(Protocol):
    def release(self) -> None: ...


class ConsistentSessionRead(Protocol):
    def session_read(self, session_id: str) -> AbstractContextManager[object, bool | None]:
        """Compose synchronous reads of one Session at a consistent boundary.

        The boundary holds no execution ownership and must end before projection,
        rendering or asynchronous waiting. SQLite readers do not reserve a writer.
        """
        ...


class SessionHarnessReader(ConsistentSessionRead, Protocol):
    def load_session_harness(self, session_id: str) -> tuple[SessionRecord, HarnessVersion]:
        """Read a Session and its referenced Harness at one consistency boundary.

        The mutable Session controls projection is isolated from the checkpoint.
        """
        ...


class PendingInputReader(ConsistentSessionRead, Protocol):
    def load_session_record(self, session_id: str) -> SessionRecord: ...

    def load_input(self, session_id: str, input_id: str) -> InputRecord | None: ...

    def load_input_state(self, session_id: str, input_id: str) -> InputState | None: ...


class ToolCallStateReader(ConsistentSessionRead, Protocol):
    """Read active Call state and the binding recorded when an attempt began."""

    def load_tool_call_state(
        self, session_id: str, identity: ToolCallIdentity
    ) -> ToolCallState | None: ...

    def load_tool_call_start(
        self, session_id: str, identity: ToolCallIdentity, attempt: int
    ) -> ToolCallStart | None: ...


class ToolCallReader(ToolCallStateReader, Protocol):
    """Read the immutable and current facts for one native tool call or batch."""

    def load_tool_call(
        self, session_id: str, identity: ToolCallIdentity, *, include_arguments: bool = True
    ) -> ToolCallRecord | None:
        """Read an accepted Call, omitting its argument payload when requested."""
        ...

    def load_tool_outcome(
        self, session_id: str, identity: ToolCallIdentity, attempt: int
    ) -> ToolOutcomeRecord | None: ...

    def load_message(self, session_id: str, message_id: str) -> MessageRecord: ...

    def load_message_fact(self, session_id: str, message_id: str) -> MessageFact: ...


class RunReferenceReader(PendingInputReader, ToolCallStateReader, Protocol):
    """Scan Session and Run heads and their referenced input and Call facts."""

    def list_sessions(self) -> list[SessionRecord]: ...

    def load_runs(self, session_id: str) -> list[RunRecord]: ...


class SessionObservationReader(PendingInputReader, ToolCallReader, Protocol):
    """Read one consistent revision and the bounded facts needed to project it."""

    def observation_revision(self, session_id: str) -> int:
        """Current committed fact revision; draft appends have their own cursor."""
        ...

    def load_run(self, session_id: str, run_id: str) -> RunRecord: ...

    def run_message_end(self, session_id: str, run_id: str) -> int:
        """Last published message position for this Run, without reading content."""
        ...

    def load_messages_after(
        self,
        session_id: str,
        *,
        after_sequence: int,
        limit: int,
        include_media: bool = True,
    ) -> tuple[list[MessageRecord], bool]:
        """Read the published suffix in Session order, retaining media references when requested."""
        ...

    def load_observation_changes(
        self,
        session_id: str,
        *,
        after_revision: int,
        through_revision: int,
        limit: int,
        cursor: FactCursor | None = None,
    ) -> SessionFactPage: ...

    def load_latest_context_header(self, session_id: str) -> ModelRequestHeader | None:
        """Read request status without materializing provider arguments."""
        ...

    def load_request_header(
        self, session_id: str, context_id: str
    ) -> ModelRequestHeader | None: ...

    def load_compaction(self, session_id: str, compaction_id: str) -> CompactionRecord: ...

    def load_compactions_in_range(
        self, session_id: str, *, first_sequence: int, last_sequence: int
    ) -> list[CompactionRecord]: ...

    def load_response_draft(
        self, session_id: str, context_id: str, *, after_cursor: int = 0, limit: int | None = None
    ) -> ResponseDraftPage | None:
        """Read current output; None means this request was replaced or closed."""
        ...


class SessionRepository(
    SessionObservationReader, RunReferenceReader, SessionHarnessReader, Protocol
):
    """Canonical Session persistence required by application behavior.

    Deployment paths, initialization and disposable catalog maintenance are
    deliberately excluded. Implementations provide atomic fact mutations and
    consistent, bounded reads for observation.
    """

    def load_harness(self, session_id: str, version_id: str | None = None) -> HarnessVersion: ...

    def message_id_at(self, session_id: str, sequence: int) -> str:
        """Read the identity at a canonical message position without loading its content."""
        ...

    def commit_session(self, request: SessionCommit) -> SessionCommitResult: ...

    def create_session(self, session: SessionRecord) -> None: ...

    def tool_outcomes_use_resource(self, session_id: str, resource_id: str) -> bool:
        """Check retained Outcomes during explicit resource deletion, including unpublished ones."""
        ...

    def commit_tool_outcome(self, outcome: ToolOutcomeRecord) -> ToolOutcomeRecord:
        """Save a certain observation without publishing history or changing Run ownership."""
        ...

    def create_delegation(self, delegation: DelegationRecord) -> DelegationRecord: ...

    def load_delegation(self, root_session_id: str, delegation_id: str) -> DelegationRecord: ...

    def load_delegation_by_id(self, delegation_id: str) -> DelegationRecord: ...

    def save_delegation(
        self, delegation: DelegationRecord, *, expected_revision: int
    ) -> DelegationRecord: ...

    def list_delegations(
        self,
        root_session_id: str,
        *,
        parent_session_id: str | None = None,
        parent_run_id: str | None = None,
    ) -> list[DelegationRecord]: ...

    def find_delegation_by_child_session(
        self, root_session_id: str, child_session_id: str
    ) -> DelegationRecord | None: ...

    def find_delegation_by_idempotency_key(
        self, root_session_id: str, idempotency_key: str
    ) -> DelegationRecord | None: ...

    def create_session_snapshot(
        self,
        session: SessionRecord,
        messages: list[MessageRecord],
        resource_references: list[SessionResourceReference] | None = None,
        harness_versions: list[HarnessVersion] | None = None,
        compactions: list[CompactionRecord] | None = None,
        resource_contents: Iterable[tuple[ResourceRecord, bytes]] = (),
        *,
        prepared_resources: bool = False,
        inputs: tuple[InputRecord, ...] = (),
        input_states: tuple[InputState, ...] | None = None,
        tool_facts: ToolCallFacts | None = None,
        call_states: tuple[ToolCallState, ...] = (),
        request_headers: tuple[ModelRequestHeader, ...] = (),
        latest_manifest: RequestManifestRecord | None = None,
    ) -> None: ...

    def save_session(self, session: SessionRecord) -> None: ...

    def list_removal_entries(
        self, *, from_catalog: bool = False
    ) -> dict[str, SessionRemovalEntry]: ...

    def trash_session_tree(
        self,
        root_session_id: str,
        session_ids: tuple[str, ...],
        *,
        validate_scope: Callable[[], None] | None = None,
        on_catalog_error: Callable[[str], None] | None = None,
    ) -> str:
        """Validate the caller's scope under the mutation locks before publication."""
        ...

    def append_message(self, message: MessageRecord) -> None: ...

    def append_messages(self, messages: list[MessageRecord]) -> None: ...

    def load_messages_tail(
        self, session_id: str, *, limit: int = 100, include_media: bool = True
    ) -> list[MessageRecord]:
        """Read at most limit messages, newest first.

        With include_media=False, resolve Input/Call/Outcome content but retain
        immutable media references for explicit request selection/materialization.
        """
        ...

    def iter_messages_before(
        self, session_id: str, *, before: int | None = None
    ) -> Generator[tuple[int, MessageRecord]]:
        """Yield newest-first messages with exclusive, backend-local cursors.

        A cursor is valid only for its Session and history epoch. Close the
        iterator after reading the required boundary to release its reader.
        """
        ...

    def truncate_messages(
        self,
        session_id: str,
        *,
        before_message_id: str,
        expected_last_message_id: str,
    ) -> MessageTruncation:
        """Atomically remove a message and its suffix, restoring its before-state.

        Reject unknown/unrecorded boundaries and stale history heads before
        writing. Run records and events remain audit facts. Execution ownership
        and application-specific restrictions belong to the caller.
        """
        ...

    def save_run(self, run: RunRecord) -> None: ...

    def append_response_draft(
        self, session_id: str, context_id: str, chunk: ResponseDraftChunk
    ) -> int:
        """Append a current request prefix before exposing it to observers."""
        ...

    def response_draft_head(self, session_id: str, context_id: str) -> ResponseDraftHead | None:
        """Read the latest fragment's position and channel without materializing its content."""
        ...

    def record_request_retry(
        self, session_id: str, context_id: str, retry: ProviderRetryNotice
    ) -> None:
        """Replace current retry progress without retaining past notices."""
        ...

    def settle_request_header(
        self,
        session_id: str,
        context_id: str,
        *,
        settled_at: datetime,
        provider_done: bool,
        usage_entry_id: str | None,
    ) -> ModelRequestHeader:
        """Settle the original request using only its header, without replacing the latest input."""
        ...

    def load_latest_context(self, session_id: str) -> ContextSnapshotRecord | None: ...

    def load_latest_request(
        self, session_id: str
    ) -> tuple[ModelRequestHeader, RequestManifestRecord] | None: ...

    def load_session(self, session_id: str) -> SessionSnapshot: ...

    def load_runtime_session(
        self,
        session_id: str,
    ) -> RuntimeSessionSnapshot: ...

    def load_session_observation(self, session_id: str) -> SessionHistorySnapshot: ...

    def load_active_compaction(self, session_id: str) -> CompactionRecord | None: ...

    def load_compactions(self, session_id: str) -> list[CompactionRecord]: ...

    def load_messages_page(
        self,
        session_id: str,
        *,
        cursor: int = 0,
        limit: int = 100,
    ) -> tuple[list[MessageRecord], int | None]: ...

    def load_run_message_counts(self, session_id: str, run_id: str) -> RunMessageCounts:
        """Read counts maintained with message publication, without historical bodies."""
        ...

    def load_run_result_references(
        self, session_id: str, run_id: str, *, delegation_id: str
    ) -> RunResultReferences:
        """Read retained result membership without message, Call, Outcome or media bodies."""
        ...

    def load_run_messages(self, session_id: str, run_id: str) -> list[MessageRecord]:
        """Read only one Run's canonical messages, in journal order."""
        ...

    def has_run_messages(self, session_id: str, run_id: str) -> bool:
        """Check retained Run membership without materializing any message body."""
        ...

    def has_input_messages(self, session_id: str) -> bool:
        """Whether canonical history retains an input to continue from."""
        ...

    def run_has_tool_error(self, session_id: str, run_id: str, *, after_revision: int) -> bool:
        """Whether this Run published a tool error after the given fact revision."""
        ...

    def find_last_assistant_message(self, session_id: str, run_id: str) -> MessageRecord | None:
        """Read one Run's most recent retained assistant response, including Call frames."""
        ...

    def find_assistant_message(
        self, session_id: str, run_id: str, turn_id: str
    ) -> MessageRecord | None:
        """Read the committed assistant response for one model turn, including Calls."""
        ...

    def find_context_provider_message(
        self, session_id: str, delivery_key: str
    ) -> MessageRecord | None:
        """Read the last durable value for one provider-fragment delivery identity."""
        ...

    def find_queued_input_message(self, session_id: str, queue_id: str) -> MessageRecord | None:
        """Find the canonical receipt of an already consumed queued input."""
        ...

    def load_run_abort(self, session_id: str, run_id: str) -> RunRecord | None:
        """Read the Run only if cancellation is requested or settled; otherwise return None."""
        ...

    def load_run_request_counts(self, session_id: str) -> tuple[RunRequestCounts, ...]: ...

    def load_pending_runs(self, session_id: str) -> list[RunRecord]:
        """Read only current-epoch Runs with execution or settlement work remaining."""
        ...

    def load_resource_references(self, session_id: str) -> list[SessionResourceReference]: ...

    def load_resource_reference(
        self, session_id: str, resource_id: str
    ) -> SessionResourceReference: ...

    def attach_resource_reference(
        self,
        session_id: str,
        reference: SessionResourceReference,
    ) -> None: ...

    def remove_resource_reference(self, session_id: str, resource_id: str) -> None: ...

    def load_session_extension_states(
        self,
        session_id: str,
    ) -> list[SessionExtensionStateRecord]: ...

    def session_mutation(
        self,
        session_id: str,
    ) -> AbstractContextManager[object, None]: ...

    def acquire_session_lock(self, session_id: str, run_id: str) -> SessionLock | None: ...

    def is_session_locked(self, session_id: str) -> bool: ...


class SessionCatalogStore(Protocol):
    """Disposable projection whose reads never inspect canonical Session state."""

    def read_catalog(self) -> SessionCatalog: ...

    def refresh_catalog(
        self,
        session_id: str,
    ) -> str | None: ...


class SessionStore(SessionRepository, SessionCatalogStore, Protocol):
    """Canonical Session facts and their disposable catalog projection."""
