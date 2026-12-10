"""Record operations shared by the two native Session backends."""

from __future__ import annotations

import re
import sqlite3
from abc import abstractmethod
from collections.abc import Iterable
from contextlib import AbstractContextManager
from datetime import datetime

from ouro.core.compaction import CompactionRecord
from ouro.core.context_snapshots import (
    ContextSnapshotRecord,
    ModelRequestHeader,
    RequestManifestRecord,
    validate_request_snapshot,
)
from ouro.core.errors import PersistenceError
from ouro.core.harness import HarnessVersion
from ouro.core.inputs import InputRecord, InputState
from ouro.core.message_frames import MessageTruncation
from ouro.core.messages import MessageRecord
from ouro.core.provider import ProviderRetryNotice
from ouro.core.resources import ResourceRecord, SessionResourceReference
from ouro.core.response_drafts import ResponseDraftPage
from ouro.core.session_commits import SessionCommit, SessionCommitConflict, SessionCommitStep
from ouro.core.session_extensions import SessionExtensionStateRecord
from ouro.core.session_ports import (
    RuntimeSessionSnapshot,
    SessionHistorySnapshot,
    SessionRepository,
    SessionSnapshot,
)
from ouro.core.state import RunRecord, RunRequestCounts, SessionRecord
from ouro.core.tool_batches import ToolCallState, validate_call_states
from ouro.core.tool_facts import ToolCallFacts, ToolCallIdentity, ToolCallRecord, ToolCallStart
from ouro.resources.media import materialize_context_media
from ouro.sessions import sqlite_facts, sqlite_resources
from ouro.sessions.snapshots import PreparedSessionSnapshot, prepare_session_snapshot
from ouro.sessions.sqlite_compactions import insert_compaction, read_compactions
from ouro.sessions.sqlite_drafts import publish_draft
from ouro.sessions.sqlite_drafts import read_page as read_draft_page
from ouro.sessions.sqlite_facts import load_snapshot as load_tool_facts
from ouro.sessions.sqlite_facts import load_states
from ouro.sessions.sqlite_inputs import (
    read_input,
    read_inputs,
    read_state,
    read_states,
    write_input,
    write_state,
)
from ouro.sessions.sqlite_observation import advance_revision
from ouro.sessions.sqlite_requests import (
    read_headers,
    read_latest_header,
    read_request_header,
    write_header,
)
from ouro.sessions.sqlite_runs import (
    read_pending_runs,
    read_request_counts,
    read_runs,
    read_runtime_session,
)
from ouro.sessions.sqlite_sessions import read_session

RECORD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")


class NativeSessionRecords(SessionRepository):
    """Compose atomic Session writes and read the native fact tables."""

    @abstractmethod
    def _record_connection(
        self, session_id: str, *, reads_head: bool = False
    ) -> AbstractContextManager[sqlite3.Connection]:
        """Open a consistent reader. A head read establishes Session existence itself."""
        ...

    @abstractmethod
    def _record_mutation(self, session_id: str) -> AbstractContextManager[sqlite3.Connection]:
        """Open a native writer under the existing Session's mutation lock."""
        ...

    @abstractmethod
    def _read_manifest(
        self, connection: sqlite3.Connection, session_id: str, context_id: str
    ) -> RequestManifestRecord: ...

    @abstractmethod
    def _load_messages(
        self, connection: sqlite3.Connection, session_id: str
    ) -> list[MessageRecord]: ...

    @abstractmethod
    def _load_harness_versions(
        self, connection: sqlite3.Connection, session_id: str
    ) -> list[HarnessVersion]: ...

    @abstractmethod
    def _read_media(self, session_id: str, resource_id: str) -> bytes: ...

    def load_response_draft(
        self, session_id: str, context_id: str, *, after_cursor: int = 0, limit: int | None = None
    ) -> ResponseDraftPage | None:
        if after_cursor < 0 or (limit is not None and limit < 1):
            raise ValueError("Draft cursor and page size must be positive")
        with self._record_connection(session_id) as connection:
            return read_draft_page(
                connection, session_id, context_id, after_cursor=after_cursor, limit=limit
            )

    def load_latest_request(
        self, session_id: str
    ) -> tuple[ModelRequestHeader, RequestManifestRecord] | None:
        with self._record_connection(session_id) as connection:
            return self._latest_request(connection, session_id)

    def _latest_request(
        self, connection: sqlite3.Connection, session_id: str
    ) -> tuple[ModelRequestHeader, RequestManifestRecord] | None:
        header = read_latest_header(connection, session_id)
        if header is None:
            return None
        manifest = self._read_manifest(connection, session_id, header.context_id)
        if manifest.context_id != header.context_id:
            raise PersistenceError("context header and input have different identities")
        return header, manifest

    def _read_latest_context(
        self, connection: sqlite3.Connection, session_id: str
    ) -> ContextSnapshotRecord | None:
        request = self._latest_request(connection, session_id)
        if request is None:
            return None
        header, body = request
        context = ContextSnapshotRecord.assemble(
            header,
            body,
            {
                key: self.load_message(session_id, key)
                for key in body.manifest.referenced_message_ids
            },
        )
        return materialize_context_media(context, lambda key: self._read_media(session_id, key))

    def load_session_observation(self, session_id: str) -> SessionHistorySnapshot:
        with (
            self.session_read(session_id),
            self._record_connection(session_id, reads_head=True) as connection,
        ):
            return self._read_history(connection, session_id)

    def _read_history(
        self, connection: sqlite3.Connection, session_id: str
    ) -> SessionHistorySnapshot:
        session = read_session(connection, session_id)
        history = SessionHistorySnapshot.model_construct(
            session=session,
            messages=self._load_messages(connection, session_id),
            runs=read_runs(connection, session_id),
            compactions=read_compactions(connection, session_id),
        )
        identity = session.context_selection.compaction_id
        if identity is not None and history.active_compaction is None:
            raise PersistenceError(f"session {session_id} references missing compaction {identity}")
        return history

    def load_session(self, session_id: str) -> SessionSnapshot:
        with (
            self.session_read(session_id),
            self._record_connection(session_id, reads_head=True) as connection,
        ):
            history = self._read_history(connection, session_id)
            request = self._latest_request(connection, session_id)
            headers = read_headers(connection, session_id)
            manifest = request[1] if request else None
            validate_request_snapshot(session_id, headers, manifest)
            facts = load_tool_facts(connection, session_id)
            states = load_states(connection, session_id)
            validate_call_states(states, facts, session_id=session_id)
            versions = self._load_harness_versions(connection, session_id)
            active_id = history.session.harness_version
            active = next((item for item in versions if item.version_id == active_id), None)
            if active is None:
                raise PersistenceError(f"Harness checkpoint not found: {active_id}")
            return SessionSnapshot.model_construct(
                session=history.session,
                messages=history.messages,
                runs=history.runs,
                compactions=history.compactions,
                request_headers=headers,
                latest_manifest=manifest,
                tool_facts=facts,
                call_states=states,
                inputs=list(read_inputs(connection, session_id)),
                input_states=list(read_states(connection, session_id)),
                extension_states=[state.model_copy(deep=True) for state in active.state.states],
                harness_versions=versions,
            )

    def load_runtime_session(self, session_id: str) -> RuntimeSessionSnapshot:
        with self._record_connection(session_id, reads_head=True) as connection:
            return read_runtime_session(connection, session_id)

    def load_pending_runs(self, session_id: str) -> list[RunRecord]:
        with self._record_connection(session_id, reads_head=True) as connection:
            session = read_session(connection, session_id)
            return read_pending_runs(connection, session_id, session.history_epoch)

    def load_runs(self, session_id: str) -> list[RunRecord]:
        with self._record_connection(session_id) as connection:
            return read_runs(connection, session_id)

    def load_compactions(self, session_id: str) -> list[CompactionRecord]:
        with self._record_connection(session_id) as connection:
            return read_compactions(connection, session_id)

    def create_session(self, session: SessionRecord) -> None:
        self.create_session_snapshot(session, [])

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
    ) -> None:
        snapshot = prepare_session_snapshot(
            session,
            messages,
            resource_references=resource_references or [],
            harness_versions=harness_versions,
            compactions=compactions or [],
            inputs=inputs,
            input_states=input_states,
            tool_facts=tool_facts,
            call_states=call_states,
            request_headers=request_headers,
            latest_manifest=latest_manifest,
        )
        with self.session_mutation(session.session_id):
            self._store_snapshot(snapshot, resource_contents, prepared_resources=prepared_resources)

    @abstractmethod
    def _store_snapshot(
        self,
        snapshot: PreparedSessionSnapshot,
        resource_contents: Iterable[tuple[ResourceRecord, bytes]],
        *,
        prepared_resources: bool,
    ) -> None:
        """Publish validated records under the caller's mutation lock."""
        ...

    def save_session(self, session: SessionRecord) -> None:
        with self.session_mutation(session.session_id):
            current = self.load_session_record(session.session_id)
            if session.history_epoch != current.history_epoch:
                raise SessionCommitConflict("Session history changed; stale Session write rejected")
            state = self.load_harness(session.session_id, current.harness_version).state
            self.commit_session(SessionCommit.for_session_update(current, session, state))

    def append_message(self, message: MessageRecord) -> None:
        self.append_messages([message])

    def append_messages(self, messages: list[MessageRecord]) -> None:
        if not messages:
            return
        with self.session_mutation(messages[0].session_id):
            current = self.load_session_record(messages[0].session_id)
            result = self.commit_session(
                SessionCommit(
                    before=current,
                    steps=tuple(SessionCommitStep(message=item) for item in messages),
                )
            )
            for supplied, stored in zip(messages, result.messages, strict=True):
                supplied.sequence = stored.sequence
                supplied.before_harness_version = stored.before_harness_version

    def truncate_messages(
        self, session_id: str, *, before_message_id: str, expected_last_message_id: str
    ) -> MessageTruncation:
        with self.session_mutation(session_id):
            current = self.load_session_record(session_id)
            if current.last_message_id != expected_last_message_id:
                raise SessionCommitConflict("session history changed; reload before truncating")
            result = self.commit_session(
                SessionCommit(before=current, before_message_id=before_message_id)
            )
            assert result.truncation is not None
            return result.truncation

    def load_active_compaction(self, session_id: str) -> CompactionRecord | None:
        with self.session_read(session_id):
            identity = self.load_session_record(session_id).context_selection.compaction_id
            return self.load_compaction(session_id, identity) if identity is not None else None

    def load_session_extension_states(self, session_id: str) -> list[SessionExtensionStateRecord]:
        return list(self.load_harness(session_id).state.states)

    def load_tool_call(
        self, session_id: str, identity: ToolCallIdentity, *, include_arguments: bool = True
    ) -> ToolCallRecord | None:
        with self._record_connection(session_id) as connection:
            return sqlite_facts.read_fact(
                connection,
                session_id,
                identity,
                ToolCallRecord,
                include_arguments=include_arguments,
            )

    def load_tool_call_start(
        self, session_id: str, identity: ToolCallIdentity, attempt: int
    ) -> ToolCallStart | None:
        with self._record_connection(session_id) as connection:
            return sqlite_facts.read_fact(
                connection, session_id, identity, ToolCallStart, attempt=attempt
            )

    def load_tool_call_state(
        self, session_id: str, identity: ToolCallIdentity
    ) -> ToolCallState | None:
        with self._record_connection(session_id) as connection:
            return sqlite_facts.read_call_state(connection, session_id, identity)

    def load_input(self, session_id: str, input_id: str) -> InputRecord | None:
        with self._record_connection(session_id) as connection:
            return read_input(connection, session_id, input_id)

    def load_input_state(self, session_id: str, input_id: str) -> InputState | None:
        with self._record_connection(session_id) as connection:
            return read_state(connection, session_id, input_id)

    def load_resource_references(self, session_id: str) -> list[SessionResourceReference]:
        with self._record_connection(session_id) as connection:
            return sqlite_resources.read_references(connection, session_id)

    def load_resource_reference(
        self, session_id: str, resource_id: str
    ) -> SessionResourceReference:
        with self._record_connection(session_id) as connection:
            return sqlite_resources.read_reference(connection, session_id, resource_id)

    def load_request_header(self, session_id: str, context_id: str) -> ModelRequestHeader | None:
        with self._record_connection(session_id) as connection:
            return read_request_header(connection, session_id, context_id)

    def record_request_retry(
        self, session_id: str, context_id: str, retry: ProviderRetryNotice
    ) -> None:
        with self._record_mutation(session_id) as connection:
            header = read_request_header(connection, session_id, context_id)
            if header is None:
                raise PersistenceError(f"request not found: {context_id}")
            write_header(connection, header.model_copy(update={"retry": retry}))
            advance_revision(connection, session_id)

    def settle_request_header(
        self,
        session_id: str,
        context_id: str,
        *,
        settled_at: datetime,
        provider_done: bool,
        usage_entry_id: str | None,
    ) -> ModelRequestHeader:
        with self._record_mutation(session_id) as connection:
            header = read_request_header(connection, session_id, context_id)
            if header is None:
                raise PersistenceError(f"latest context does not match {context_id}")
            completed = header.settled(
                context_id=context_id,
                settled_at=settled_at,
                provider_done=provider_done,
                usage_entry_id=usage_entry_id,
            )
            if completed != header:
                write_header(connection, completed)
                advance_revision(connection, session_id)
            return completed

    def load_latest_context_header(self, session_id: str) -> ModelRequestHeader | None:
        with self._record_connection(session_id) as connection:
            return read_latest_header(connection, session_id)

    def load_run_request_counts(self, session_id: str) -> tuple[RunRequestCounts, ...]:
        with self._record_connection(session_id) as connection:
            return read_request_counts(connection, session_id)


def write_snapshot_records(
    connection: sqlite3.Connection, snapshot: PreparedSessionSnapshot
) -> None:
    """Insert the records both backends store in native tables, in the publishing transaction."""
    sqlite_facts.write_facts(connection, snapshot.tool_facts.records)
    for call in snapshot.call_states:
        sqlite_facts.write_call_state(connection, call)
    for record in snapshot.inputs:
        write_input(connection, record)
    for state in snapshot.input_states:
        write_state(connection, state)
    for compaction in snapshot.compactions:
        insert_compaction(connection, compaction)
    for header in snapshot.request_headers:
        write_header(connection, header)
        if (
            snapshot.latest_manifest is not None
            and header.context_id == snapshot.latest_manifest.context_id
        ):
            publish_draft(connection, header)


def validated_record_id(value: str, *, kind: str) -> str:
    if not RECORD_ID.fullmatch(value):
        raise ValueError(f"invalid {kind} id: {value!r}")
    return value


def validated_page_args(cursor: int, limit: int) -> tuple[int, int]:
    if cursor < 0:
        raise ValueError("cursor must be non-negative")
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    return cursor, limit
