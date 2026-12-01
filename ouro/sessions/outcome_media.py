"""Persist media from a tool Outcome once and reuse it when the Outcome is replayed."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

from ouro.core.content import media_resource_ids
from ouro.core.resources import ResourceRecord, ResourceSource, SessionResourceReference
from ouro.core.session_commits import SessionCommit
from ouro.core.tool_facts import ToolOutcomeRecord
from ouro.resources.files import (
    create_resource,
    read_resource_content,
    require_published_resource,
    session_resource_directory,
)
from ouro.resources.media import capture_outcome_media, materialize_outcome_media
from ouro.sessions import sqlite_facts
from ouro.sessions.sqlite_resources import read_reference


def capture_stored_outcome(
    connection: sqlite3.Connection,
    root: Path,
    outcome: ToolOutcomeRecord,
    attach: Callable[[SessionResourceReference], None],
) -> ToolOutcomeRecord:
    session_id = outcome.session_id
    for identity in media_resource_ids(outcome.value.content_blocks):
        require_published_resource(
            session_resource_directory(root, session_id),
            read_reference(connection, session_id, identity),
        )
    previous = sqlite_facts.read_fact(
        connection, session_id, outcome.identity, ToolOutcomeRecord, attempt=outcome.attempt
    )
    if previous == outcome:
        return outcome

    def read(identity: str) -> bytes:
        return read_resource_content(
            session_resource_directory(root, session_id),
            read_reference(connection, session_id, identity),
        )

    def publish(source: ResourceSource, media_type: str, content: bytes) -> ResourceRecord:
        record = create_resource(
            root, session_id, (content,), source=source, media_type=media_type, internal=True
        )
        attach(SessionResourceReference(**record.model_dump()))
        return record

    value = materialize_outcome_media(outcome, read)
    assert value is not None
    return capture_outcome_media(value, materialize_outcome_media(previous, read), publish)


def capture_commit_outcomes(
    connection: sqlite3.Connection,
    root: Path,
    request: SessionCommit,
    attach: Callable[[SessionResourceReference], None],
) -> SessionCommit:
    outcomes = tuple(
        capture_stored_outcome(connection, root, outcome, attach)
        for outcome in request.tool_facts.outcomes
    )
    facts = request.tool_facts.model_copy(update={"outcomes": outcomes})
    return request.model_copy(update={"tool_facts": facts})
