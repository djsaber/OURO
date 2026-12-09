"""Prepare a Session decision and publish its shared native records in the caller's transaction."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from ouro.core.compaction import CompactionRecord, plan_compaction_withdrawal
from ouro.core.context_snapshots import ModelRequestHeader
from ouro.core.harness import HarnessVersion
from ouro.core.message_frames import MessageTruncation
from ouro.core.messages import MessageFact
from ouro.core.session_commits import (
    HistoryBoundaryUnavailable,
    PreparedSessionCommit,
    SessionCommit,
    SessionCommitConflict,
    prepare_session_commit,
)
from ouro.core.state import SessionRecord
from ouro.core.tool_facts import ToolCallFacts, ToolOutcomeRecord
from ouro.sessions.sqlite_compactions import (
    find_compaction,
    insert_compaction,
    read_compaction,
    read_references,
    update_compaction_boundary,
)
from ouro.sessions.sqlite_drafts import publish_draft
from ouro.sessions.sqlite_facts import (
    load_required,
    prepare_commit_facts,
    write_call_state,
    write_facts,
)
from ouro.sessions.sqlite_inputs import read_commit_input_states, write_input, write_state
from ouro.sessions.sqlite_observation import advance_revision
from ouro.sessions.sqlite_requests import read_latest_header, read_request_header, write_header
from ouro.sessions.sqlite_runs import count_new_runs, read_pending_runs, restore_session_with_runs
from ouro.sessions.sqlite_sessions import read_session


@dataclass(frozen=True)
class HistoryCut:
    boundary: MessageTruncation
    message_ids: set[str]
    input_ids: tuple[str, ...]


def read_commit_head(connection: sqlite3.Connection, request: SessionCommit) -> SessionRecord:
    current = read_session(connection, request.before.session_id)
    if current.last_commit_id == request.operation_id:
        raise SessionCommitConflict("commit already applied; query the domain result")
    return current


def prepare_native_commit(
    connection: sqlite3.Connection,
    request: SessionCommit,
    current: SessionRecord,
    *,
    load_harness: Callable[[str, str], HarnessVersion],
    find_message: Callable[[str], MessageFact | None],
    cut: HistoryCut | None,
) -> tuple[PreparedSessionCommit, dict[str, tuple[str, ...]]]:
    session_id = current.session_id
    restore = None
    withdrawal = None
    updated_compactions: tuple[CompactionRecord, ...] = ()
    if cut is not None:
        version_id = cut.boundary.first_removed.before_harness_version
        if version_id is None:
            raise HistoryBoundaryUnavailable("message has no Harness checkpoint")
        restore = load_harness(session_id, version_id)
        retained = cut.boundary.last_retained
        withdrawal = plan_compaction_withdrawal(
            read_references(connection, session_id),
            cut.message_ids,
            last_retained_message_id=retained.message_id if retained else None,
        )
        updated_compactions = tuple(
            read_compaction(connection, session_id, identity).with_history_boundary(anchor)
            for identity, anchor in withdrawal.moved_anchors.items()
        )

    source = request.current_request_source()
    if isinstance(source, ModelRequestHeader):
        current_request = read_request_header(connection, session_id, source.context_id)
    elif source == "latest":
        current_request = read_latest_header(connection, session_id)
    else:
        current_request = None
    compaction_id, message_id = request.context_source_ids(current)
    withdrawn_inputs = cut.input_ids if cut else ()
    facts, resources = prepare_commit_facts(connection, request, current)
    prepared = prepare_session_commit(
        request,
        current,
        load_harness(session_id, current.harness_version) if request.steps else None,
        truncation=cut.boundary if cut else None,
        restore=restore,
        compaction_withdrawal=withdrawal,
        updated_compactions=updated_compactions,
        compaction_sources=(
            tuple(
                fact
                for key in request.compaction.referenced_message_ids
                if (fact := find_message(key)) is not None
            )
            if request.compaction
            else ()
        ),
        media_source=find_message(message_id) if message_id is not None else None,
        selected_compaction=(
            find_compaction(connection, session_id, compaction_id)
            if compaction_id is not None
            else None
        ),
        current_request=current_request,
        input_states=read_commit_input_states(connection, request, current, withdrawn_inputs),
        withdrawn_input_ids=withdrawn_inputs,
        tool_facts=facts,
        pending_runs=tuple(read_pending_runs(connection, session_id, current.history_epoch))
        if cut
        else (),
    )
    if prepared.runs:
        prepared.result.session.run_count += count_new_runs(connection, session_id, prepared.runs)
    return prepared, resources


def write_commit_records(connection: sqlite3.Connection, decision: PreparedSessionCommit) -> None:
    result = decision.result
    session = result.session
    session_id = session.session_id
    revision = advance_revision(connection, session_id)
    for record in decision.inputs:
        write_input(connection, record)
    for state in decision.input_states:
        write_state(connection, state, revision=revision)
    write_facts(connection, decision.tool_facts.records)
    for call in decision.call_states:
        write_call_state(connection, call, revision=revision)
    for identity in decision.removed_compaction_ids:
        connection.execute(
            "DELETE FROM compactions WHERE session_id = ? AND compaction_id = ?",
            (session_id, identity),
        )
    for item in decision.updated_compactions:
        update_compaction_boundary(connection, item)
    if decision.compaction is not None:
        insert_compaction(connection, decision.compaction, revision=revision)
    if decision.request_header is not None:
        write_header(connection, decision.request_header)
        publish_draft(connection, decision.request_header)
    if decision.invalidate_context:
        connection.execute("DELETE FROM latest_contexts WHERE session_id = ?", (session_id,))
    restore_session_with_runs(connection, session, decision.runs, revision=revision)
    if result.truncation is not None:
        connection.execute(
            "UPDATE runs SET needs_recovery = 0 WHERE session_id = ? "
            "AND history_epoch != ? AND needs_recovery = 1",
            (session_id, session.history_epoch),
        )
    result.published_at(revision)


def write_tool_outcome(connection: sqlite3.Connection, outcome: ToolOutcomeRecord) -> None:
    proposed = ToolCallFacts(outcomes=(outcome,))
    prepared = proposed.prepare(
        session_id=outcome.session_id,
        history_epoch=0,
        active_runs={},
        existing=load_required(connection, outcome.session_id, proposed),
    )
    if prepared.outcomes:
        write_facts(connection, prepared.outcomes)
        advance_revision(connection, outcome.session_id)
