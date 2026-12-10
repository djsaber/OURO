from __future__ import annotations

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Barrier, Event

import pytest

import ouro.application.sessions.service as session_service_module
from ouro.application.contracts.sessions import SessionCatalogQuery, SessionView
from ouro.application.inputs.source_history import freeze_source_history
from ouro.application.sessions.service import SessionService
from ouro.core.agents import (
    AgentCatalogSnapshot,
    AgentDefinition,
    DelegationRecord,
    DelegationResult,
    ResultDelivery,
)
from ouro.core.compaction import (
    CompactionRecord,
)
from ouro.core.context import (
    ContextBuilder,
    ContextMetrics,
    ProviderContext,
    estimate_message_tokens,
)
from ouro.core.context_selection import ContextSelection, MessageBoundary
from ouro.core.context_snapshots import ContextSnapshotRecord
from ouro.core.errors import PersistenceError, SessionBranchError, SessionBusyError
from ouro.core.messages import MessageRecord, ToolResultReference
from ouro.core.reasoning import ReasoningRequest
from ouro.core.session_extensions import SessionExtensionStateRecord
from ouro.core.state import RunRecord, SessionRecord
from ouro.core.tools import ToolCallRequest, ToolDefinition
from ouro.sessions.backends.files.store import LocalSessionStore
from ouro.sessions.backends.sqlite.store import SQLiteSessionStore
from ouro.sessions.layout import DATA_LAYOUT_VERSION
from tests.context_facts import save_context
from tests.harness_state import replace_harness_state
from tests.session_storage import read_session_payload, session_connection, write_session_payload
from tests.session_summaries import commit_summary
from tests.tool_batches import seed_tool_messages


def _service(
    tmp_path, backend="files"
) -> tuple[LocalSessionStore | SQLiteSessionStore, SessionService]:
    store = (
        LocalSessionStore(tmp_path)
        if backend == "files"
        else SQLiteSessionStore(tmp_path / "ouro.db")
    )
    store.initialize()
    return store, SessionService(store)


def test_session_create_and_rename_persist_explicit_identity_and_title_state(tmp_path) -> None:
    store, sessions = _service(tmp_path)

    created = sessions.create(title="  First   task  ")
    renamed = sessions.rename(created.session.session_id, "User title")
    reloaded = store.load_session(created.session.session_id).session

    assert created.session.root_session_id == created.session.session_id
    assert created.session.title == "First task"
    assert created.session.title_source == "fallback"
    assert renamed.session.title == "User title"
    assert renamed.session.title_source == "user"
    assert reloaded.title == renamed.session.title
    assert reloaded.title_source == renamed.session.title_source


def test_session_view_projects_subagent_delegation_identity() -> None:
    view = SessionView.from_record(
        SessionRecord(
            session_id="ses_child",
            title="Child",
            session_kind="subagent",
            root_session_id="ses_root",
            parent_session_id="ses_root",
            delegation_id="dlg_child",
        )
    )

    assert view.session_kind == "subagent"
    assert view.root_session_id == "ses_root"
    assert view.parent_session_id == "ses_root"
    assert view.delegation_id == "dlg_child"


def test_session_run_result_projects_terminal_text_without_exposing_store(tmp_path) -> None:
    store, sessions = _service(tmp_path)
    session = sessions.create(title="Run result").session
    run = RunRecord(session_id=session.session_id, status="completed")
    store.save_run(run)
    store.append_message(
        MessageRecord.text(
            session_id=session.session_id,
            run_id=run.run_id,
            role="assistant",
            text="done",
            sequence=1,
        )
    )

    result = sessions.run_result(session.session_id, run.run_id)

    assert result.run == run
    assert result.final_text == "done"


@pytest.mark.parametrize("backend", ("files", "sqlite"))
def test_run_record_reads_exact_identity_without_loading_history(tmp_path, backend, monkeypatch):
    store = (
        LocalSessionStore(tmp_path)
        if backend == "files"
        else SQLiteSessionStore(tmp_path / "ouro.db")
    )
    store.initialize()
    sessions = SessionService(store)
    session = sessions.create(title="Exact Run").session
    first = RunRecord(session_id=session.session_id, status="completed", model="first")
    second = RunRecord(session_id=session.session_id, status="running", model="second")
    store.save_run(first)
    store.save_run(second)
    for run, text in ((first, "first answer"), (second, "other answer")):
        store.append_message(
            MessageRecord.text(
                session_id=session.session_id,
                run_id=run.run_id,
                role="assistant",
                text=text,
            )
        )

    def reject_history(*args, **kwargs):
        raise AssertionError("One Run read must not load Session history")

    for method in (
        "load_session",
        "load_runtime_session",
        "load_runs",
        "load_run_messages",
    ):
        monkeypatch.setattr(store, method, reject_history)
    assert sessions.run_record(session.session_id, first.run_id) == first
    result = sessions.run_result(session.session_id, first.run_id)
    assert result.run == first
    assert result.final_text == "first answer"
    with pytest.raises(PersistenceError, match="Run not found"):
        sessions.run_record(session.session_id, "run_missing")


@pytest.mark.parametrize("backend", ("files", "sqlite"))
def test_observation_snapshot_has_atomic_high_water_without_historical_events(
    tmp_path,
    backend: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = (
        LocalSessionStore(tmp_path / "files")
        if backend == "files"
        else SQLiteSessionStore(tmp_path / "sqlite" / "ouro.db")
    )
    store.initialize()
    sessions = SessionService(store)
    session = sessions.create(title="Observed").session
    completed = RunRecord(session_id=session.session_id, status="completed")
    active = RunRecord(session_id=session.session_id, status="running")
    store.save_run(completed)
    store.save_run(active)
    stored_session = store.load_session_record(session.session_id)
    store.save_session(stored_session.model_copy(update={"active_run_id": active.run_id}))
    store.append_message(
        MessageRecord.text(
            session_id=session.session_id,
            run_id=completed.run_id,
            role="assistant",
            text="persisted history",
            sequence=1,
        )
    )

    def reject_complete_history(*_args, **_kwargs):
        raise AssertionError("Host observation must not materialize unrelated session collections")

    monkeypatch.setattr(store, "load_session", reject_complete_history)

    snapshot = sessions.observation_snapshot(session.session_id)

    assert snapshot.session.session_id == session.session_id
    assert snapshot.position.revision == store.observation_revision(session.session_id)
    assert snapshot.messages[0].text_content == "persisted history"
    assert snapshot.events == ()
    assert {run.run_id for run in snapshot.runs} == {completed.run_id, active.run_id}


@pytest.mark.parametrize("backend", ("files", "sqlite"))
def test_message_batch_round_trip_preserves_independent_semantics(tmp_path, backend: str) -> None:
    store = (
        LocalSessionStore(tmp_path / "files")
        if backend == "files"
        else SQLiteSessionStore(tmp_path / "sqlite" / "ouro.db")
    )
    store.initialize()
    session = SessionRecord(title="Message contract")
    store.create_session(session)
    roles = ("system", "user", "harness", "assistant", "tool_result")
    messages = [
        MessageRecord.text(
            session_id=session.session_id,
            role=role,
            text=f"{role} content",
            sequence=index,
            semantic_tag=f"{role.replace('_', '-')}-context",
        ).model_copy(
            update={
                "tool_result": ToolResultReference(tool_call_id="call_1", tool_name="lookup")
                if role == "tool_result"
                else None
            }
        )
        for index, role in enumerate(roles, start=1)
    ]

    native_request = MessageRecord(
        session_id=session.session_id,
        role="assistant",
        tool_calls=[ToolCallRequest(id="call_1", name="lookup")],
    )
    seed_tool_messages(store, native_request, [messages[-1]])
    store.append_messages(messages)
    reloaded = store.load_session(session.session_id).messages

    assert [message.role for message in reloaded] == list(roles)
    assert [message.semantic_tag for message in reloaded] == [
        "system-context",
        "user-context",
        "harness-context",
        "assistant-context",
        "tool-result-context",
    ]


def test_session_run_history_reads_run_facts_without_full_history(tmp_path, monkeypatch) -> None:
    store, sessions = _service(tmp_path)
    session = sessions.create(title="Run history").session
    runs = (
        RunRecord(session_id=session.session_id, run_id="run_1", status="completed"),
        RunRecord(session_id=session.session_id, run_id="run_2", status="completed"),
    )
    for run in runs:
        store.save_run(run)

    def unexpected_history(*_args, **_kwargs):
        raise AssertionError("run history must not load messages")

    monkeypatch.setattr(store, "load_session_observation", unexpected_history)
    monkeypatch.setattr(store, "load_session", unexpected_history)
    assert sessions.run_history(session.session_id) == runs


@pytest.mark.parametrize("backend", ["file", "sqlite"])
@pytest.mark.parametrize(
    "description", ["Original description.", "Original description.\n\nPreviously rendered rule."]
)
def test_session_context_preserves_stored_tool_descriptions(tmp_path, backend, description) -> None:
    store = (
        LocalSessionStore(tmp_path / "sessions")
        if backend == "file"
        else SQLiteSessionStore(tmp_path / "sessions.db")
    )
    store.initialize()
    sessions = SessionService(store)
    session = sessions.create(title="Stored tool contract").session
    prepared = ProviderContext(
        tools=[
            ToolDefinition(
                name="Boundary", description=description, batch_behavior="exclusive"
            ).model_dump()
        ]
    )
    save_context(
        store,
        ContextSnapshotRecord(
            session_id=session.session_id,
            run_id="run_1",
            turn_id="turn_1",
            model_round=1,
            provider_id="test",
            model_id="test-model",
            metrics=ContextMetrics(estimated_input_tokens=0, estimated_fixed_tokens=0),
            provider_context=prepared,
        ),
    )

    restored = sessions.context(session.session_id)

    assert restored is not None
    assert restored.provider_context == prepared
    assert restored.provider_context.tools[0]["description"] == description


def test_session_context_reads_prepared_values_without_reprojection(tmp_path, monkeypatch) -> None:
    store, sessions = _service(tmp_path)
    session = sessions.create(title="Prepared context").session
    message = MessageRecord.text(session_id=session.session_id, role="user", text="hello")
    view = (
        ContextBuilder()
        .build(messages=[message], tools=[])
        .model_copy(update={"context_id": "ctx_tampered"})
    )
    save_context(
        store,
        ContextSnapshotRecord(
            context_id="ctx_tampered",
            session_id=session.session_id,
            run_id="run_1",
            turn_id="turn_1",
            model_round=1,
            provider_id="test",
            model_id="test-model",
            provider_context=view.provider_context,
            metrics=view.metrics,
        ),
    )

    def forbidden(*args, **kwargs):
        pytest.fail("query reprojected prepared Provider input")

    import ouro.core.context as contexts

    monkeypatch.setattr(contexts, "model_visible_message", forbidden)
    monkeypatch.setattr(ContextBuilder, "build", forbidden)
    assert sessions.context_status(session.session_id) is not None
    assert sessions.context(session.session_id).provider_context == view.provider_context


def test_message_page_does_not_load_full_large_session(monkeypatch, tmp_path) -> None:
    store, sessions = _service(tmp_path)
    session = SessionRecord(title="Large", message_count=250)
    messages = [
        MessageRecord.text(
            session_id=session.session_id,
            role="user",
            text=f"message {sequence}",
            sequence=sequence,
        )
        for sequence in range(1, 251)
    ]
    store.create_session_snapshot(session, messages)

    def fail_full_load(*args, **kwargs):
        del args, kwargs
        raise AssertionError("paged query must not load the full Session snapshot")

    monkeypatch.setattr(store, "load_session", fail_full_load)
    page = sessions.message_page(session.session_id, limit=25)

    assert len(page.messages) == 25
    assert page.messages[0].text_content == "message 1"
    assert page.messages[-1].text_content == "message 25"
    assert page.next_cursor is not None


def test_open_session_returns_bounded_detail_without_loading_history(
    monkeypatch,
    tmp_path,
) -> None:
    store, sessions = _service(tmp_path)
    session = SessionRecord(title="Bounded detail")
    run = RunRecord(session_id=session.session_id, status="completed")
    session = session.model_copy(update={"last_run_id": run.run_id})
    store.create_session_snapshot(
        session,
        [
            MessageRecord.text(
                session_id=session.session_id,
                role="user",
                text="history",
                sequence=1,
            )
        ],
    )
    store.save_run(run)

    def reject_full_history(*_args, **_kwargs):
        raise AssertionError("open must not load complete Session history")

    monkeypatch.setattr(store, "load_session", reject_full_history)
    detail = sessions.open(session.session_id, recover=False)

    assert detail.session.session_id == session.session_id
    assert detail.recent_run == run


@pytest.mark.asyncio
async def test_generated_title_is_sanitized_and_never_overwrites_user_title(tmp_path) -> None:
    store, sessions = _service(tmp_path)
    generated_session = sessions.create(title="Fallback").session

    async def generator(_session, _messages) -> str:
        return "  Generated\n title  "

    generated = await sessions.generate_title(generated_session.session_id, generator)
    renamed = sessions.rename(generated_session.session_id, "User title")
    ignored = await sessions.generate_title(generated_session.session_id, generator)

    assert generated.session.title == "Generated title"
    assert generated.session.title_source == "generated"
    assert renamed.session.title_source == "user"
    assert ignored.session.title == "User title"
    assert store.load_session(generated_session.session_id).session.title == "User title"


@pytest.mark.asyncio
async def test_title_generation_failure_keeps_fallback_and_returns_diagnostic(tmp_path) -> None:
    _, sessions = _service(tmp_path)
    session = sessions.create(title="Fallback").session

    async def failing_generator(_session, _messages) -> str:
        raise RuntimeError("title provider unavailable")

    result = await sessions.generate_title(session.session_id, failing_generator)

    assert result.session.title == "Fallback"
    assert result.session.title_source == "fallback"
    assert result.diagnostics[0].code == "session_title_generation_failed"


@pytest.mark.asyncio
async def test_title_generation_loads_messages_without_complete_history(
    tmp_path,
    monkeypatch,
) -> None:
    store, sessions = _service(tmp_path)
    session = sessions.create(title="Fallback").session
    message = MessageRecord.text(
        session_id=session.session_id,
        role="user",
        text="title source",
        sequence=1,
    )
    store.append_message(message)

    def reject_aggregate(*_args, **_kwargs):
        raise AssertionError("title generation must not load events or Run state")

    monkeypatch.setattr(store, "load_session", reject_aggregate)
    monkeypatch.setattr(store, "load_runtime_session", reject_aggregate)

    async def generator(_session, messages) -> str:
        assert [item.message_id for item in messages] == [message.message_id]
        return "Generated"

    result = await sessions.generate_title(session.session_id, generator)

    assert result.session.title == "Generated"


def test_session_mutation_succeeds_with_visible_diagnostic_when_index_refresh_fails(
    monkeypatch,
    tmp_path,
) -> None:
    store, sessions = _service(tmp_path)
    monkeypatch.setattr(
        store,
        "refresh_catalog",
        lambda _session_id: "index disk unavailable",
    )

    result = sessions.create(title="Canonical first")

    assert store.load_session(result.session.session_id).session.title == ("Canonical first")
    assert result.diagnostics[0].code == "session_index_refresh_failed"
    assert result.diagnostics[0].recoverable is True


def test_session_update_reports_projection_failure_until_explicit_rebuild(
    monkeypatch,
    tmp_path,
) -> None:
    store, sessions = _service(tmp_path)
    session = sessions.create(title="Before").session
    original_write_index = store._catalog._write

    def fail_write_index(_index):
        raise PersistenceError("injected index failure")

    monkeypatch.setattr(store._catalog, "_write", fail_write_index)
    renamed = sessions.rename(session.session_id, "After")
    assert renamed.diagnostics[0].code == "session_index_refresh_failed"

    monkeypatch.setattr(store._catalog, "_write", original_write_index)
    stale_catalog = sessions.catalog()
    rebuilt = store.rebuild_catalog()

    assert stale_catalog.entries[0].title == "Before"
    assert rebuilt.sessions[0].title == "After"


def test_session_update_and_catalog_read_never_scan_unrelated_sessions(
    monkeypatch,
    tmp_path,
) -> None:
    store, sessions = _service(tmp_path)
    first = sessions.create(title="First").session
    second = sessions.create(title="Second").session

    def reject_full_scan():
        raise AssertionError("incremental update must not scan every session")

    monkeypatch.setattr(store._catalog, "scan", reject_full_scan)
    sessions.rename(first.session_id, "First renamed")

    by_id = {entry.session_id: entry for entry in store.read_catalog().sessions}
    assert by_id[first.session_id].title == "First renamed"
    assert by_id[second.session_id].title == "Second"


def test_catalog_filters_rebuildable_typed_entries(tmp_path) -> None:
    store, sessions = _service(tmp_path)
    first = sessions.create(title="Alpha work", workspace="C:/work/alpha").session
    second = sessions.create(title="Beta work", workspace="C:/work/beta").session
    sessions.set_tags(first.session_id, ["important", "python"])
    sessions.set_archived(second.session_id, True)

    result = sessions.catalog(
        SessionCatalogQuery(text="alpha", archived=False, tags=frozenset({"python"}))
    )

    assert [entry.session_id for entry in result.entries] == [first.session_id]
    assert result.entries[0].root_session_id == first.session_id
    assert result.entries[0].health == "ok"
    assert store.read_catalog().data_layout_version == DATA_LAYOUT_VERSION


@pytest.mark.parametrize("backend", ("files", "sqlite"))
def test_catalog_filters_by_complete_model_route(tmp_path, backend) -> None:
    store = (
        LocalSessionStore(tmp_path)
        if backend == "files"
        else SQLiteSessionStore(tmp_path / "ouro.db")
    )
    store.initialize()
    sessions = SessionService(store)
    selected = sessions.create(current_model="alpha/fast").session
    sessions.create(current_model="beta/fast")
    sessions.create(current_model="alpha/slow")
    sessions.create()

    result = sessions.catalog(SessionCatalogQuery(model="alpha/fast"))

    assert [entry.session_id for entry in result.entries] == [selected.session_id]
    payload = result.entries[0].model_dump(mode="json")
    assert payload["current_model"] == "alpha/fast"
    assert "current_provider" not in payload
    assert "current_endpoint" not in payload


def test_unfiltered_catalog_reuses_the_store_projection_order(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, sessions = _service(tmp_path)
    sessions.create(session_id="ses_first", title="First")
    sessions.create(session_id="ses_second", title="Second")
    expected = tuple(entry.session_id for entry in store.read_catalog().sessions)

    def unexpected_query_projection(*_args: object) -> None:
        raise AssertionError("an unfiltered catalog must not filter or re-sort its projection")

    monkeypatch.setattr(
        session_service_module,
        "_filter_entries",
        unexpected_query_projection,
    )

    result = sessions.catalog()

    assert tuple(entry.session_id for entry in result.entries) == expected


def test_archive_does_not_load_complete_session_history(tmp_path, monkeypatch) -> None:
    store, sessions = _service(tmp_path)
    session = sessions.create(title="Archive").session

    def reject_full_history(*_args, **_kwargs):
        raise AssertionError("archive must inspect only Session and delegation state")

    monkeypatch.setattr(store, "load_session", reject_full_history)

    archived = sessions.set_archived(session.session_id, True)

    assert archived.session.archived is True


def test_catalog_searches_only_bounded_fields_and_latest_preview(tmp_path) -> None:
    store, sessions = _service(tmp_path)
    session = sessions.create(title="Search").session
    first = MessageRecord.text(
        session_id=session.session_id,
        role="user",
        text="historical-needle",
        sequence=1,
    )
    second = MessageRecord.text(
        session_id=session.session_id,
        role="assistant",
        text="latest preview",
        sequence=2,
    ).model_copy(update={"reasoning_content": "private-reasoning-needle"})
    store.append_message(first)
    store.append_message(second)
    canonical = store.load_session(session.session_id).session
    store.save_session(
        canonical.model_copy(update={"message_count": 2, "last_message_id": second.message_id})
    )
    store.rebuild_catalog()

    historical = sessions.catalog(SessionCatalogQuery(text="historical-needle"))
    latest = sessions.catalog(SessionCatalogQuery(text="latest preview"))
    reasoning = sessions.catalog(SessionCatalogQuery(text="private-reasoning-needle"))

    assert historical.entries == ()
    assert [entry.session_id for entry in latest.entries] == [session.session_id]
    assert reasoning.entries == ()
    assert latest.entries[0].last_message_preview == "latest preview"
    assert "historical-needle" not in store._catalog.index_path.read_text(encoding="utf-8")


def test_catalog_keeps_valid_sessions_visible_when_another_session_is_corrupt(tmp_path) -> None:
    store, sessions = _service(tmp_path)
    valid = sessions.create(title="Valid").session
    corrupt_dir = store.sessions_dir / "ses_corrupt"
    corrupt_dir.mkdir()
    (corrupt_dir / "session-data.sqlite3").write_text("{broken", encoding="utf-8")
    store.rebuild_catalog()

    result = sessions.catalog()

    by_id = {entry.session_id: entry for entry in result.entries}
    assert by_id[valid.session_id].health == "ok"
    assert by_id["ses_corrupt"].health == "corrupt"


@pytest.mark.parametrize("backend", ("files", "sqlite"))
def test_catalog_scoped_trash_does_not_decode_canonical_records(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    store, sessions = _service(tmp_path, backend)
    root = sessions.create(session_id="ses_corrupt_root", title="Corrupt root").session
    side = sessions.create_side_conversation(root.session_id, "Explain the failure").session
    child = SessionRecord(
        session_id="ses_corrupt_child",
        title="Child",
        session_kind="subagent",
        root_session_id=root.session_id,
        parent_session_id=root.session_id,
        delegation_id="dlg_corrupt_child",
    )
    store.create_session(child)
    sessions.set_archived(root.session_id, True)
    sessions.set_archived(side.session_id, True)
    head = json.loads(read_session_payload(store, root.session_id))
    write_session_payload(
        store,
        root.session_id,
        json.dumps({**head, "session_kind": [], "title": [], "archived": False}),
    )
    write_session_payload(store, side.session_id, "{broken")
    rebuilt = {entry.session_id: entry for entry in store.rebuild_catalog().sessions}
    assert not rebuilt[root.session_id].archived
    assert rebuilt[side.session_id].archived

    def unexpected_canonical_read(_session_id: str) -> None:
        raise AssertionError("catalog-scoped trash must not decode canonical records")

    load_session_record = store.load_session_record
    monkeypatch.setattr(store, "load_session_observation", unexpected_canonical_read)
    monkeypatch.setattr(store, "load_session_record", unexpected_canonical_read)
    result = sessions.trash_from_catalog(root.session_id)

    assert result.session_id == root.session_id
    assert set(result.session_ids) == {root.session_id, child.session_id, side.session_id}
    assert store.read_catalog().sessions == []
    for session_id in result.session_ids:
        with pytest.raises(FileNotFoundError):
            load_session_record(session_id)
    if backend == "files":
        assert not (store.sessions_dir / root.session_id).exists()
        assert not (store.sessions_dir / child.session_id).exists()
        trashed = store.trash_sessions_dir / result.trash_id / "sessions"
        assert (trashed / root.session_id).is_dir()
        assert (trashed / child.session_id).is_dir()


@pytest.mark.parametrize("backend", ["files", "sqlite"])
def test_removal_retains_indexed_links_when_only_a_relationship_field_is_damaged(tmp_path, backend):
    store, sessions = _service(tmp_path, backend)
    root = sessions.create().session.session_id
    side = sessions.create_side_conversation(root, "Side").session.session_id
    child = SessionRecord(
        session_kind="subagent", root_session_id=root, parent_session_id=root, delegation_id="dlg"
    )
    store.create_session(child)
    store.rebuild_catalog()
    for identity, field in (
        (child.session_id, "session_kind"),
        (side, "context_source_session_id"),
    ):
        raw = json.loads(read_session_payload(store, identity))
        write_session_payload(store, identity, json.dumps({**raw, field: []}))

    expected = {root, child.session_id, side}
    assert set(sessions.trash_scope(root)[1]) == expected
    store.rebuild_catalog()
    assert set(sessions.trash(root).session_ids) == expected
    assert store.read_catalog().sessions == []


def test_catalog_error_does_not_block_explicit_trash(tmp_path) -> None:
    store, sessions = _service(tmp_path)
    session = sessions.create(session_id="ses_catalog_error", title="Readable").session
    index_path = store._catalog.index_path
    payload = json.loads(index_path.read_text(encoding="utf-8"))
    payload["sessions"][0].pop("session_kind")
    index_path.write_text(json.dumps(payload), encoding="utf-8")

    entry = sessions.catalog().entries[0]

    assert entry.catalog_error is not None
    assert entry.health is None
    result = sessions.trash_from_catalog(session.session_id)

    assert result.session_ids == (session.session_id,)
    with pytest.raises(FileNotFoundError):
        store.load_session_record(session.session_id)


@pytest.mark.parametrize("backend", ["files", "sqlite"])
@pytest.mark.parametrize("catalog_selected", [False, True])
def test_removal_preserves_opaque_tree_and_clears_its_active_storage(
    tmp_path, backend, catalog_selected
):
    store, sessions = _service(tmp_path, backend)
    root = sessions.create().session.session_id
    side = sessions.create_side_conversation(root, "Side").session.session_id
    child = SessionRecord(
        session_kind="subagent",
        root_session_id=side,
        parent_session_id=side,
        delegation_id="dlg_child",
    )
    store.create_session(child)  # Published before its catalog refresh.
    child_head = json.loads(read_session_payload(store, child.session_id))
    write_session_payload(store, child.session_id, json.dumps({**child_head, "status": []}))
    other = sessions.create().session.session_id
    resources = tmp_path / "sessions" / side / "resources" / "files"
    resources.mkdir(parents=True, exist_ok=True)
    (resources / "attachment").write_bytes(b"retained")
    write_session_payload(store, root, "{broken")
    if backend == "files":
        (store.sessions_dir / root / "commit.json").write_bytes(b"bad decision")
        (store.sessions_dir / side / "session-data.sqlite3").unlink()
    else:
        write_session_payload(store, side, b"\xff")
        with session_connection(store, side) as db:
            db.execute("INSERT INTO response_streams VALUES (?, 'ctx')", (side,))
            db.execute(
                "INSERT INTO response_drafts VALUES (?, 1, 'text', CAST(x'fe' AS TEXT))", (side,)
            )

    result = (sessions.trash_from_catalog if catalog_selected else sessions.trash)(root)

    assert set(result.session_ids) == {root, side, child.session_id}
    assert [row.session_id for row in store.list_sessions()] == [other]
    assert [row.session_id for row in store.read_catalog().sessions] == [other]
    assert not (tmp_path / "sessions" / side).exists()
    trash = tmp_path / "trash" / "sessions" / result.trash_id
    if backend == "files":
        trash /= "sessions"
        assert (trash / root / "commit.json").read_bytes() == b"bad decision"
    else:
        with session_connection(store, other) as db:
            assert db.execute("SELECT count(*) FROM response_drafts").fetchone() == (0,)
            records = json.loads(
                db.execute(
                    "SELECT payload FROM trashed_sessions WHERE trash_id = ?", (result.trash_id,)
                ).fetchone()[0]
            )["records"]
        assert [side, {"blob_hex": "ff"}] in records["sessions"]["rows"]
        assert records["response_drafts"]["rows"] == [[side, 1, "text", {"text_hex": "fe"}]]
    assert (trash / side / "resources" / "files" / "attachment").read_bytes() == b"retained"


@pytest.mark.parametrize("backend", ["files", "sqlite"])
def test_archive_observes_delegation_created_before_lock_acquisition(
    tmp_path, monkeypatch, backend
):
    store, sessions = _service(tmp_path, backend)
    root = sessions.create().session.session_id
    writer = (
        LocalSessionStore(tmp_path) if backend == "files" else SQLiteSessionStore(store.database)
    )
    mutation = store.session_mutation

    def publish_then_lock(identity):
        writer.create_delegation(
            DelegationRecord(
                root_session_id=root,
                parent_session_id=root,
                parent_run_id="run_parent",
                idempotency_key="archive-race",
                task_description="Inspect",
                prompt_digest="sha256:inspect",
                definition=AgentDefinition(
                    agent_id="general", name="General", description="Inspect"
                ),
            )
        )
        return mutation(identity)

    monkeypatch.setattr(store, "session_mutation", publish_then_lock)
    with pytest.raises(SessionBusyError, match="unresolved"):
        sessions.set_archived(root, True)
    assert not sessions.view(root).archived
    assert len(store.list_delegations(root)) == 1


def test_files_removal_rebuilds_an_unreadable_catalog_from_survivors(tmp_path):
    store, sessions = _service(tmp_path)
    removed = sessions.create().session.session_id
    kept = sessions.create().session.session_id
    store._catalog.index_path.write_bytes(b"{broken index")
    result = sessions.trash_from_catalog(removed)
    assert result.session_ids == (removed,)
    assert [entry.session_id for entry in store.read_catalog().sessions] == [kept]


def test_files_failed_trash_restores_archived_selection_and_side_links(tmp_path, monkeypatch):
    store, sessions = _service(tmp_path)
    root = sessions.create().session.session_id
    side = sessions.create_side_conversation(root).session.session_id
    sessions.set_archived(root, True)
    before = store.read_catalog()
    for identity in (root, side):
        write_session_payload(store, identity, "{broken")

    replace = Path.replace

    def fail_publish(path, target):
        if path.parent == store.trash_sessions_dir and path.name.endswith(".staging"):
            raise OSError("busy trash directory")
        return replace(path, target)

    with monkeypatch.context() as failure:
        failure.setattr(Path, "replace", fail_publish)
        with pytest.raises(PersistenceError, match="busy trash directory"):
            sessions.trash(root)

    assert store.read_catalog() == before
    assert sessions.trash(root).session_ids == (root, side)


@pytest.mark.parametrize("backend", ["files", "sqlite"])
def test_orphan_group_with_a_damaged_owner_uses_the_selected_physical_id(tmp_path, backend):
    store, sessions = _service(tmp_path, backend)
    siblings = ("ses_z", "ses_a")
    for identity in siblings:
        child = SessionRecord(
            session_id=identity,
            session_kind="subagent",
            root_session_id="unreadable owner",
            parent_session_id="ses_missing",
            delegation_id=f"dlg_{identity}",
        )
        store.create_session(child)
    root, members = sessions.trash_scope(siblings[0])
    assert (root, members) == (siblings[0], siblings)
    result = sessions.trash(root, confirmed_session_ids=members)
    assert (result.session_id, result.session_ids) == (root, members)
    assert store.list_sessions() == []


def test_stale_unreadable_projection_does_not_block_explicit_trash(
    tmp_path,
) -> None:
    store, sessions = _service(tmp_path)
    session = sessions.create(session_id="ses_repaired", title="Repaired").session
    canonical_payload = read_session_payload(store, session.session_id)
    write_session_payload(store, session.session_id, "{broken")
    store.rebuild_catalog()
    write_session_payload(store, session.session_id, canonical_payload)

    result = sessions.trash_from_catalog(session.session_id)

    assert result.session_ids == (session.session_id,)
    with pytest.raises(FileNotFoundError):
        store.load_session_record(session.session_id)


def test_catalog_marks_incompatible_session_record_as_unsupported_version(tmp_path) -> None:
    store, sessions = _service(tmp_path)
    session = sessions.create(title="Old record").session
    raw = json.loads(read_session_payload(store, session.session_id))
    raw.pop("schema_version")
    write_session_payload(store, session.session_id, json.dumps(raw))

    store.rebuild_catalog()

    result = sessions.catalog()
    entry = next(item for item in result.entries if item.session_id == session.session_id)
    assert entry.health == "unsupported_version"


@pytest.mark.parametrize("selected", [1, 2, 3])
def test_branch_remaps_messages_and_expands_complete_tool_exchange(tmp_path, selected) -> None:
    store, sessions = _service(tmp_path)
    source = sessions.create(title="Tool task").session

    def message(role, sequence, text):
        return MessageRecord.text(
            session_id=source.session_id,
            run_id="run_source",
            role=role,
            sequence=sequence,
            text=text,
        )

    def result(identity, sequence):
        return message("tool_result", sequence, identity).model_copy(
            update={"tool_result": ToolResultReference(tool_call_id=identity, tool_name="Read")}
        )

    assistant = message("assistant", 2, "").model_copy(
        update={
            "tool_calls": [ToolCallRequest(id=identity, name="Read") for identity in ("a", "b")]
        }
    )
    first, last = result("b", 3), result("a", 5)
    seed_tool_messages(store, assistant, [first, last])
    history = [message("user", 1, "read"), assistant, first, message("harness", 4, "state"), last]
    for record in history:
        store.append_message(record)

    branch = sessions.branch(source.session_id, history[selected].message_id)
    copied = store.load_session(branch.session.session_id).messages
    assert branch.session.parent_session_id == branch.session.root_session_id == source.session_id
    assert branch.session.title == source.title
    assert branch.session.forked_from_message_id == history[selected].message_id
    assert [m.metadata["source_message_id"] for m in copied] == [m.message_id for m in history]
    assert [m.sequence for m in copied] == [1, 2, 3, 4, 5]
    assert all(m.run_id is None and m.turn_id is None for m in copied)
    assert [branch.message_id_map[m.message_id] for m in history] == [m.message_id for m in copied]
    assert [m.message_id for m in store.load_session(source.session_id).messages] == [
        m.message_id for m in history
    ]


def test_branch_preserves_canonical_title_state_without_display_markers(tmp_path) -> None:
    _store, sessions = _service(tmp_path)
    source = sessions.create(title="User-owned title", title_source="user").session

    branch = sessions.branch(source.session_id, None).session

    assert branch.title == source.title
    assert branch.title_source == source.title_source
    assert branch.parent_session_id == source.session_id
    assert branch.root_session_id == source.root_session_id
    assert branch.forked_from_message_id is None
    assert branch.forked_from_run_id is None


def test_branch_does_not_load_complete_session_or_runtime_aggregate(
    tmp_path,
    monkeypatch,
) -> None:
    store, sessions = _service(tmp_path)
    source = sessions.create(title="Source").session
    message = MessageRecord.text(
        session_id=source.session_id,
        role="user",
        text="branch here",
        sequence=1,
    )
    store.append_message(message)

    def reject_aggregate(*_args, **_kwargs):
        raise AssertionError("branch must load only its required source collections")

    monkeypatch.setattr(store, "load_session", reject_aggregate)
    monkeypatch.setattr(store, "load_runtime_session", reject_aggregate)

    result = sessions.branch(source.session_id, message.message_id)

    assert result.source_message_id == message.message_id


def test_branch_rejects_incomplete_tool_exchange_and_reports_previous_boundary(tmp_path) -> None:
    store, sessions = _service(tmp_path)
    source = sessions.create(title="Incomplete").session
    user = MessageRecord.text(
        session_id=source.session_id,
        role="user",
        text="do it",
        sequence=1,
    )
    assistant = MessageRecord.text(
        session_id=source.session_id,
        role="assistant",
        text="",
        sequence=2,
    ).model_copy(update={"tool_calls": [ToolCallRequest(id="call_missing", name="Write")]})
    seed_tool_messages(store, assistant, [])
    store.append_message(user)
    store.append_message(assistant)

    with pytest.raises(SessionBranchError, match=user.message_id):
        sessions.branch(source.session_id, assistant.message_id)

    following = MessageRecord.text(
        session_id=source.session_id, role="user", text="new turn", sequence=3
    )
    store.append_message(following)
    assert (
        sessions.branch(source.session_id, following.message_id).session.forked_from_message_id
        == following.message_id
    )


@pytest.mark.parametrize("backend", ("files", "sqlite"))
def test_editing_exported_extension_state_preserves_checkpoint(tmp_path, backend) -> None:
    store, sessions = _service(tmp_path, backend)
    session = sessions.create().session
    replace_harness_state(
        store,
        SessionExtensionStateRecord(
            session_id=session.session_id,
            owner_id="dev.example.preferences",
            state_schema_version=1,
            payload={"items": ["original"]},
        ),
    )

    exported = sessions.export(session.session_id)
    exported.extension_states[0].payload["items"].append("edited")
    active = next(
        version
        for version in exported.harness_versions
        if version.version_id == exported.session.harness_version
    )
    assert active.state.states[0].payload == {"items": ["original"]}


@pytest.mark.parametrize("backend", ("files", "sqlite"))
def test_branch_applies_extension_copy_and_reset_policies(tmp_path, backend) -> None:
    store = (
        LocalSessionStore(tmp_path) if backend == "files" else SQLiteSessionStore(tmp_path / "db")
    )
    store.initialize()
    sessions = SessionService(store)
    source = sessions.create(title="Extension lifecycle").session
    first = MessageRecord.text(
        session_id=source.session_id,
        role="user",
        text="define state",
        sequence=1,
    )
    projection = MessageRecord.text(
        session_id=source.session_id,
        role="system",
        semantic_tag="example-projection",
        text="active state",
        sequence=2,
    )
    branch_point = MessageRecord.text(
        session_id=source.session_id,
        role="user",
        text="continue",
        sequence=3,
    )
    tail = MessageRecord.text(
        session_id=source.session_id, role="assistant", text="done", sequence=4
    )
    for message in (first, projection, branch_point, tail):
        store.append_message(message)
    replace_harness_state(
        store,
        SessionExtensionStateRecord(
            session_id=source.session_id,
            owner_id="dev.example.reset_state",
            state_schema_version=2,
            branch_policy="reset",
            projection_semantic_tags=("example-projection",),
            payload={"status": "active"},
        ),
    )
    replace_harness_state(
        store,
        SessionExtensionStateRecord(
            session_id=source.session_id,
            owner_id="dev.example.preferences",
            state_schema_version=1,
            branch_policy="copy",
            payload={"detail": "concise"},
        ),
    )

    exported = sessions.export(source.session_id)
    assert {state.owner_id for state in exported.extension_states} == {
        "dev.example.reset_state",
        "dev.example.preferences",
    }

    summary = CompactionRecord(
        session_id=source.session_id,
        strategy_id="test",
        trigger="manual",
        summary="RESET-ONLY: active state. The task continues.",
        covered_message_count=3,
        covered_end_message_id=branch_point.message_id,
        history_boundary_message_id=tail.message_id,
    )
    safe = summary.model_copy(
        update={
            "compaction_id": "cmp_safe_prefix",
            "summary": "The user defined the task.",
            "covered_message_count": 1,
            "covered_end_message_id": first.message_id,
            "history_boundary_message_id": first.message_id,
        }
    )
    commit_summary(store, safe)
    summary.previous_compaction_id = safe.compaction_id
    commit_summary(store, summary)
    sessions.set_context_selection(
        source.session_id,
        ContextSelection(
            compaction_id=summary.compaction_id,
            media_elided_through=MessageBoundary(message_id=projection.message_id, sequence=2),
        ),
    )
    for result in (
        sessions.branch(source.session_id, tail.message_id),
        sessions.create_side_conversation(source.session_id, "Explain the task"),
    ):
        snapshot = store.load_session(result.session.session_id)
        assert [message.text_content for message in snapshot.messages] == [
            "define state",
            "continue",
            "done",
        ]
        assert projection.message_id not in result.message_id_map
        assert len(snapshot.extension_states) == 1
        assert snapshot.extension_states[0].owner_id == "dev.example.preferences"
        assert snapshot.extension_states[0].session_id == result.session.session_id
        (inherited,) = snapshot.compactions
        assert inherited.summary == safe.summary
        assert inherited.covered_message_count == 1
        assert inherited.covered_end_message_id == snapshot.messages[0].message_id
        assert inherited.history_boundary_message_id == snapshot.messages[0].message_id
        assert snapshot.session.context_selection == ContextSelection(
            compaction_id=inherited.compaction_id,
            media_elided_through=MessageBoundary(
                message_id=snapshot.messages[0].message_id, sequence=1
            ),
        )


def test_branch_rejects_reset_projection_as_branch_point(tmp_path) -> None:
    store, sessions = _service(tmp_path)
    source = sessions.create(title="Projection boundary").session
    projection = MessageRecord.text(
        session_id=source.session_id,
        role="system",
        semantic_tag="plan-context",
        text="current plan",
        sequence=1,
    )
    store.append_message(projection)
    replace_harness_state(
        store,
        SessionExtensionStateRecord(
            session_id=source.session_id,
            owner_id="dev.ouro.plan",
            state_schema_version=1,
            branch_policy="reset",
            projection_semantic_tags=("plan-context",),
            payload={"steps": []},
        ),
    )

    with pytest.raises(SessionBranchError, match="must reset"):
        sessions.branch(source.session_id, projection.message_id)
    side = sessions.create_side_conversation(source.session_id, "Explain the plan")
    assert side.source_message_id is None
    assert not store.load_session(side.session.session_id).messages
    assert freeze_source_history(store, side.session.session_id, input_budget=1024) is None
    question = MessageRecord.text(session_id=source.session_id, role="user", text="test result")
    store.append_message(question)
    tail = MessageRecord.text(
        session_id=source.session_id,
        role="system",
        text="current state",
        semantic_tag="plan-context",
    )
    store.append_message(tail)
    progress = freeze_source_history(store, side.session.session_id, input_budget=1024)
    assert progress and progress.after and progress.after.message_id == projection.message_id
    summary = CompactionRecord(
        session_id=source.session_id,
        strategy_id="test",
        trigger="manual",
        summary="Test finished.",
        covered_message_count=3,
        covered_end_message_id=tail.message_id,
        history_boundary_message_id=tail.message_id,
    )
    commit_summary(store, summary)
    after_summary = sessions.create_side_conversation(source.session_id, "Explain the result")
    inherited = store.load_active_compaction(after_summary.session.session_id)
    assert inherited is None
    assert after_summary.source_message_id == question.message_id


def test_branch_honors_extension_reject_policy(tmp_path) -> None:
    store, sessions = _service(tmp_path)
    source = sessions.create(title="Unbranchable extension").session
    message = MessageRecord.text(
        session_id=source.session_id,
        role="user",
        text="branch",
        sequence=1,
    )
    store.append_message(message)
    replace_harness_state(
        store,
        SessionExtensionStateRecord(
            session_id=source.session_id,
            owner_id="dev.example.unbranchable",
            state_schema_version=1,
            branch_policy="reject",
            payload={"external_transaction": "open"},
        ),
    )

    with pytest.raises(SessionBranchError, match="dev.example.unbranchable"):
        sessions.branch(source.session_id, message.message_id)


def test_sqlite_branch_applies_extension_reset_policy(tmp_path) -> None:
    store = SQLiteSessionStore(tmp_path / "sqlite" / "ouro.db")
    store.initialize()
    sessions = SessionService(store)
    source = sessions.create(title="SQLite extension lifecycle").session
    projection = MessageRecord.text(
        session_id=source.session_id,
        role="system",
        semantic_tag="example-projection",
        text="state projection",
        sequence=1,
    )
    branch_point = MessageRecord.text(
        session_id=source.session_id,
        role="user",
        text="continue",
        sequence=2,
    )
    store.append_message(projection)
    store.append_message(branch_point)
    replace_harness_state(
        store,
        SessionExtensionStateRecord(
            session_id=source.session_id,
            owner_id="dev.example.reset_state",
            state_schema_version=2,
            branch_policy="reset",
            projection_semantic_tags=("example-projection",),
            payload={"status": "active"},
        ),
    )

    result = sessions.branch(source.session_id, branch_point.message_id)
    snapshot = store.load_session(result.session.session_id)

    assert [message.text_content for message in snapshot.messages] == ["continue"]
    assert snapshot.extension_states == []


def test_branch_refuses_to_publish_dangling_resource_references(tmp_path) -> None:
    store, sessions = _service(tmp_path)
    source = sessions.create(title="Resource").session
    message = MessageRecord.text(
        session_id=source.session_id,
        role="user",
        text="with file",
        sequence=1,
    ).model_copy(update={"resource_refs": ["resource_1"]})
    store.append_message(message)

    with pytest.raises(SessionBranchError, match="ResourceService"):
        sessions.branch(source.session_id, message.message_id)


@pytest.mark.parametrize("backend", ("files", "sqlite"))
@pytest.mark.parametrize(
    "status",
    ("queued", "running", "waiting_approval", "waiting_user", "waiting_child"),
)
def test_branch_rejects_durable_active_run(tmp_path, backend: str, status: str) -> None:
    store = (
        LocalSessionStore(tmp_path / "files")
        if backend == "files"
        else SQLiteSessionStore(tmp_path / "sqlite" / "ouro.db")
    )
    store.initialize()
    sessions = SessionService(store)
    source = SessionRecord(
        title="Active source",
        status="running" if status in {"queued", "running", "waiting_child"} else status,
        active_run_id="run_active",
        reasoning_request=ReasoningRequest(mode="enabled", effort="high"),
    )
    store.create_session(source)
    store.save_run(
        RunRecord(
            run_id="run_active",
            session_id=source.session_id,
            status=status,
        )
    )
    message = MessageRecord.text(
        session_id=source.session_id,
        run_id="run_active",
        role="user",
        text="durable point",
        sequence=1,
    )
    store.append_message(message)

    with pytest.raises(SessionBusyError, match="active Run"):
        sessions.branch(source.session_id, message.message_id)

    assert [record.session_id for record in store.list_sessions()] == [source.session_id]


@pytest.mark.parametrize("backend", ("files", "sqlite"))
def test_branch_rejects_concurrent_live_owner(tmp_path, backend: str) -> None:
    store = (
        LocalSessionStore(tmp_path / "files")
        if backend == "files"
        else SQLiteSessionStore(tmp_path / "sqlite" / "ouro.db")
    )
    store.initialize()
    sessions = SessionService(store)
    source = sessions.create(title="Live source").session
    message = MessageRecord.text(
        session_id=source.session_id,
        role="user",
        text="durable point",
        sequence=1,
    )
    store.append_message(message)
    live_lock = store.acquire_session_lock(source.session_id, "run_live")
    assert live_lock is not None

    try:
        with pytest.raises(SessionBusyError, match="live Run owns"):
            sessions.branch(source.session_id, message.message_id)
    finally:
        live_lock.release()

    assert [record.session_id for record in store.list_sessions()] == [source.session_id]


def test_branch_publish_failure_leaves_source_unchanged_and_no_partial_branch(
    monkeypatch,
    tmp_path,
) -> None:
    store, sessions = _service(tmp_path)
    source = sessions.create(title="Atomic branch").session
    message = MessageRecord.text(
        session_id=source.session_id,
        role="user",
        text="branch here",
        sequence=1,
    )
    store.append_message(message)
    replace_harness_state(
        store,
        SessionExtensionStateRecord(
            session_id=source.session_id,
            owner_id="dev.example.copy",
            state_schema_version=1,
            branch_policy="copy",
            payload={"value": 1},
        ),
    )
    before = store.load_session(source.session_id).model_dump()
    import ouro.sessions.backends.files.store as files

    original = files.replace_path_with_retry

    def fail_snapshot_publish(source, destination) -> None:
        if source.name.startswith(".stage_") and destination.parent == store.sessions_dir:
            raise PersistenceError("injected branch publish failure")
        original(source, destination)

    monkeypatch.setattr(files, "replace_path_with_retry", fail_snapshot_publish)

    with pytest.raises(PersistenceError, match="injected branch publish failure"):
        sessions.branch(source.session_id, message.message_id)

    assert store.load_session(source.session_id).model_dump() == before
    assert list(store.sessions_dir.glob("*.staging")) == []
    assert [path for path in store.sessions_dir.glob("*/session-data.sqlite3")] == [
        store.sessions_dir / source.session_id / "session-data.sqlite3"
    ]


def test_repeated_branch_requests_create_distinct_lineage_preserving_sessions(tmp_path) -> None:
    store, sessions = _service(tmp_path)
    source = sessions.create(title="Repeat branch").session
    message = MessageRecord.text(
        session_id=source.session_id,
        role="user",
        text="branch twice",
        sequence=1,
    )
    store.append_message(message)

    first = sessions.branch(source.session_id, message.message_id)
    second = sessions.branch(source.session_id, message.message_id)

    assert first.session.session_id != second.session.session_id
    assert first.session.forked_from_message_id == second.session.forked_from_message_id
    assert store.load_session(first.session.session_id).messages[0].message_id != (
        store.load_session(second.session.session_id).messages[0].message_id
    )


@pytest.mark.parametrize("backend", ("files", "sqlite"))
def test_branch_inherits_only_compaction_lineage_available_at_boundary(
    tmp_path,
    backend: str,
) -> None:
    store = (
        LocalSessionStore(tmp_path / "files")
        if backend == "files"
        else SQLiteSessionStore(tmp_path / "sqlite" / "ouro.db")
    )
    store.initialize()
    sessions = SessionService(store)
    source = sessions.create(title="Compacted source").session
    messages = [
        MessageRecord.text(
            session_id=source.session_id,
            role=role,
            text=text,
            sequence=index,
        )
        for index, (role, text) in enumerate(
            (
                ("user", "first request"),
                ("assistant", "first answer"),
                ("user", "retained request"),
                ("assistant", "retained answer"),
                ("user", "rewrite this request"),
                ("assistant", "later answer"),
            ),
            start=1,
        )
    ]
    for message in messages:
        store.append_message(message)

    first = CompactionRecord(
        session_id=source.session_id,
        strategy_id="test",
        trigger="manual",
        summary="first summary",
        covered_message_count=1,
        covered_end_message_id=messages[0].message_id,
        history_boundary_message_id=messages[1].message_id,
        context_metrics_after=ContextBuilder().build(messages=messages[:2], tools=[]).metrics,
    )
    later = CompactionRecord(
        session_id=source.session_id,
        previous_compaction_id=first.compaction_id,
        strategy_id="test",
        trigger="manual",
        summary="later summary",
        covered_message_count=4,
        covered_end_message_id=messages[3].message_id,
        history_boundary_message_id=messages[5].message_id,
    )
    commit_summary(store, first)
    commit_summary(store, later)

    result = sessions.branch(
        source.session_id,
        messages[3].message_id,
    )
    branch = store.load_session(result.session.session_id)

    assert [message.text_content for message in branch.messages] == [
        "first request",
        "first answer",
        "retained request",
        "retained answer",
    ]
    assert result.source_message_id == messages[3].message_id
    assert len(branch.compactions) == 2
    inherited = branch.compactions[-1]
    assert inherited.compaction_id != later.compaction_id
    assert inherited.metadata["source_compaction_id"] == later.compaction_id
    assert inherited.covered_message_count == 4
    assert inherited.covered_end_message_id == result.message_id_map[messages[3].message_id]
    assert inherited.history_boundary_message_id == result.message_id_map[messages[3].message_id]
    assert branch.session.context_selection.compaction_id == inherited.compaction_id
    assert inherited.context_metrics_after is None

    earlier = sessions.branch(source.session_id, messages[2].message_id)
    inherited = store.load_active_compaction(earlier.session.session_id)
    assert inherited is not None and inherited.covered_message_count == 1
    assert inherited.metadata["source_compaction_id"] == first.compaction_id
    assert first.context_metrics_after is not None
    assert inherited.context_metrics_after is not None
    expected_input_tokens = first.context_metrics_after.estimated_input_tokens + sum(
        estimate_message_tokens(message) for message in messages[2:3]
    )
    assert inherited.context_metrics_after.estimated_input_tokens == expected_input_tokens
    assert inherited.estimated_tokens_after == expected_input_tokens
    assert (
        inherited.metadata["branch_context_extended_through_message_id"]
        == (earlier.message_id_map[messages[2].message_id])
    )

    first_boundary = sessions.branch(source.session_id, None)
    empty_branch = store.load_session(first_boundary.session.session_id)
    assert empty_branch.messages == []
    assert empty_branch.compactions == []
    assert empty_branch.session.context_selection.compaction_id is None
    assert empty_branch.session.last_message_id is None
    assert empty_branch.session.message_count == 0
    assert first_boundary.source_message_id is None


def test_trash_discards_unfinished_durable_run_and_moves_session_tree_atomically(
    tmp_path,
) -> None:
    store, sessions = _service(tmp_path)
    running = SessionRecord(title="Running", status="running", active_run_id="run_active")
    store.create_session(running)
    store.save_run(RunRecord(session_id=running.session_id, run_id="run_active", status="running"))

    result = sessions.trash(running.session_id)

    assert result.session_ids == (running.session_id,)
    assert not (store.sessions_dir / running.session_id).exists()
    assert (
        store.trash_sessions_dir
        / result.trash_id
        / "sessions"
        / running.session_id
        / "session-data.sqlite3"
    ).exists()


@pytest.mark.parametrize("backend", ["files", "sqlite"])
def test_trash_accepts_session_with_incompatible_runtime_records(tmp_path, backend) -> None:
    store = (
        LocalSessionStore(tmp_path / "files")
        if backend == "files"
        else SQLiteSessionStore(tmp_path / "sqlite" / "ouro.db")
    )
    store.initialize()
    sessions = SessionService(store)
    session = SessionRecord(title="Old runtime")
    run = RunRecord(
        session_id=session.session_id,
        run_id="run_old_contract",
        status="completed",
        agent_catalog=AgentCatalogSnapshot(),
    )
    store.create_session(session)
    store.save_run(run)
    payload = json.loads(run.model_dump_json())
    payload["agent_catalog"]["schema_version"] = 999
    if backend == "files":
        with session_connection(store, session.session_id) as connection:
            connection.execute(
                "UPDATE runs SET payload = ? WHERE session_id = ? AND run_id = ?",
                (json.dumps(payload), session.session_id, run.run_id),
            )
    else:
        with closing(sqlite3.connect(store.database)) as connection:
            connection.execute(
                "UPDATE runs SET payload = ? WHERE session_id = ? AND run_id = ?",
                (json.dumps(payload), session.session_id, run.run_id),
            )
            connection.commit()

    with pytest.raises(PersistenceError):
        store.load_run(session.session_id, run.run_id)

    result = sessions.trash(session.session_id)

    assert result.session_ids == (session.session_id,)
    with pytest.raises(FileNotFoundError):
        store.load_session_record(session.session_id)


@pytest.mark.parametrize("backend", ["files", "sqlite"])
def test_trash_accepts_root_with_incompatible_delegation_record(tmp_path, backend) -> None:
    store = (
        LocalSessionStore(tmp_path / "files")
        if backend == "files"
        else SQLiteSessionStore(tmp_path / "sqlite" / "ouro.db")
    )
    store.initialize()
    sessions = SessionService(store)
    root = SessionRecord(session_id="ses_old_root")
    child = SessionRecord(
        session_id="ses_old_child",
        session_kind="subagent",
        root_session_id=root.session_id,
        parent_session_id=root.session_id,
        delegation_id="dlg_old_contract",
    )
    store.create_session(root)
    store.create_session(child)
    relation = store.create_delegation(
        DelegationRecord(
            delegation_id=child.delegation_id,
            idempotency_key="old/delegation",
            root_session_id=root.session_id,
            parent_session_id=root.session_id,
            parent_run_id="run_old_parent",
            task_description="Old child",
            prompt_digest="sha256:old-child",
            definition=AgentDefinition(
                agent_id="general",
                name="General",
                description="Old child",
            ),
        )
    )
    payload = relation.model_dump(mode="json")
    payload["execution_mode"] = "foreground"
    if backend == "files":
        relation_path = (
            store.sessions_dir / root.session_id / "delegations" / f"{relation.delegation_id}.json"
        )
        relation_path.write_text(json.dumps(payload), encoding="utf-8")
    else:
        with closing(sqlite3.connect(store.database)) as connection:
            connection.execute(
                "UPDATE delegations SET payload = ? WHERE delegation_id = ?",
                (json.dumps(payload), relation.delegation_id),
            )
            connection.commit()

    with pytest.raises(PersistenceError, match="execution_mode"):
        store.list_delegations(root.session_id)

    result = sessions.trash(root.session_id)

    with pytest.raises(FileNotFoundError):
        store.load_session_record(root.session_id)
    with pytest.raises(FileNotFoundError):
        store.load_session_record(child.session_id)
    assert set(result.session_ids) == {root.session_id, child.session_id}


@pytest.mark.parametrize("backend", ["files", "sqlite"])
def test_root_archive_and_trash_preserve_agent_descendant_scope(tmp_path, backend) -> None:
    store = (
        LocalSessionStore(tmp_path / "files")
        if backend == "files"
        else SQLiteSessionStore(tmp_path / "sqlite" / "ouro.db")
    )
    store.initialize()
    sessions = SessionService(store)
    root = SessionRecord(session_id="ses_agent_root", title="Agent root")
    parent = RunRecord(
        run_id="run_agent_parent",
        session_id=root.session_id,
        status="completed",
    )
    store.create_session(root)
    store.save_run(parent)
    definition = AgentDefinition(
        agent_id="general",
        name="General",
        description="General subagent.",
    )
    relation = store.create_delegation(
        DelegationRecord(
            delegation_id="dlg_agent_child",
            idempotency_key="host/agent-child",
            root_session_id=root.session_id,
            parent_session_id=root.session_id,
            parent_run_id=parent.run_id,
            task_description="Preserve descendant history",
            prompt_digest="sha256:agent-child",
            definition=definition,
        )
    )
    child = SessionRecord(
        session_id="ses_agent_child",
        session_kind="subagent",
        root_session_id=root.session_id,
        parent_session_id=root.session_id,
        delegation_id=relation.delegation_id,
        status="running",
        active_run_id="run_agent_child",
        last_run_id="run_agent_child",
    )
    child_run = RunRecord(
        run_id="run_agent_child",
        session_id=child.session_id,
        parent_run_id=parent.run_id,
        status="running",
    )
    store.create_session(child)
    store.save_run(child_run)
    relation = store.save_delegation(
        relation.model_copy(
            update={
                "spawn_state": "submitted",
                "child_session_id": child.session_id,
                "current_child_run_id": child_run.run_id,
            }
        ),
        expected_revision=relation.revision,
    )

    relation = store.save_delegation(
        relation.model_copy(
            update={
                "result": DelegationResult(
                    child_session_id=child.session_id,
                    child_run_id=child_run.run_id,
                    terminal_status="completed",
                    delivery=ResultDelivery(status="skipped"),
                )
            }
        ),
        expected_revision=relation.revision,
    )
    with pytest.raises(SessionBusyError, match="active or unresolved Agent descendant"):
        sessions.set_archived(root.session_id, True)

    store.save_run(child_run.model_copy(update={"status": "completed"}))
    store.save_session(child.model_copy(update={"status": "idle", "active_run_id": None}))
    assert sessions.set_archived(root.session_id, True).session.archived is True

    result = sessions.trash(child.session_id)

    assert set(result.session_ids) == {root.session_id, child.session_id}
    with pytest.raises(FileNotFoundError):
        store.load_session_record(root.session_id)
    with pytest.raises(FileNotFoundError):
        store.load_session_record(child.session_id)


@pytest.mark.parametrize("backend", ("files", "sqlite"))
@pytest.mark.parametrize("scope_source", ("canonical", "catalog"))
def test_trash_tree_refuses_concurrent_live_owner_without_partial_removal(
    tmp_path,
    backend: str,
    scope_source: str,
) -> None:
    store = (
        LocalSessionStore(tmp_path / "files")
        if backend == "files"
        else SQLiteSessionStore(tmp_path / "sqlite" / "ouro.db")
    )
    store.initialize()
    sessions = SessionService(store)
    root = SessionRecord(session_id="ses_live_root")
    store.create_session(root)
    side = sessions.create_side_conversation(root.session_id, "Explain timeout").session
    nested = sessions.create_side_conversation(side.session_id, "Explain retry").session
    child = SessionRecord(
        session_id="ses_live_child",
        session_kind="subagent",
        root_session_id=side.session_id,
        parent_session_id=side.session_id,
        delegation_id="dlg_live_child",
    )
    store.create_session(child)
    delegation = store.create_delegation(
        DelegationRecord(
            delegation_id=child.delegation_id,
            idempotency_key="side/child",
            root_session_id=side.session_id,
            parent_session_id=side.session_id,
            parent_run_id="run_side",
            child_session_id=child.session_id,
            task_description="Inspect retry",
            prompt_digest="sha256:retry",
            definition=AgentDefinition(agent_id="general", name="General", description="Inspect"),
        )
    )
    unrelated = sessions.create(title="Other investigation").session.session_id
    store.rebuild_catalog()
    live_lock = store.acquire_session_lock(child.session_id, "run_live")
    assert live_lock is not None

    trash = sessions.trash if scope_source == "canonical" else sessions.trash_from_catalog
    try:
        with pytest.raises(SessionBusyError, match="live runtime owns"):
            trash(root.session_id)
    finally:
        live_lock.release()

    tree = {root.session_id, side.session_id, nested.session_id, child.session_id}
    assert {record.session_id for record in store.list_sessions()} == tree | {unrelated}
    assert set(sessions.trash_scope(side.session_id)[1]) == tree - {root.session_id}
    result = trash(root.session_id)
    assert set(result.session_ids) == tree
    assert [entry.session_id for entry in store.read_catalog().sessions] == [unrelated]
    assert [record.session_id for record in store.list_sessions()] == [unrelated]
    if backend == "files":
        archived = store.trash_sessions_dir / result.trash_id / "sessions"
        assert {item.name for item in archived.iterdir()} == tree
        assert (
            archived / side.session_id / "delegations" / f"{delegation.delegation_id}.json"
        ).is_file()
    else:
        with closing(sqlite3.connect(store.database)) as connection:
            (payload,) = connection.execute(
                "SELECT payload FROM trashed_sessions WHERE trash_id = ?", (result.trash_id,)
            ).fetchone()
        archive = json.loads(payload)
        assert set(archive["session_ids"]) == tree
        records = archive["records"]["delegations"]
        assert [row[records["columns"].index("delegation_id")] for row in records["rows"]] == [
            delegation.delegation_id
        ]


@pytest.mark.parametrize("backend", ["files", "sqlite"])
@pytest.mark.parametrize("scope_source", ["canonical", "catalog"])
def test_trash_detects_branch_published_while_acquiring_locks(
    tmp_path, backend, scope_source, monkeypatch
):
    store = (
        LocalSessionStore(tmp_path)
        if backend == "files"
        else SQLiteSessionStore(tmp_path / "ouro.db")
    )
    store.initialize()
    sessions = SessionService(store)
    source = sessions.create().session.session_id
    trash = sessions.trash if scope_source == "canonical" else sessions.trash_from_catalog
    acquire = store.acquire_session_lock

    def publish_branch(session_id, owner):
        lock = acquire(session_id, owner)
        sessions.create_side_conversation(source, "Created during deletion")
        return lock

    with monkeypatch.context() as patch:
        patch.setattr(store, "acquire_session_lock", publish_branch)
        with pytest.raises(SessionBusyError, match="tree changed"):
            trash(source)
    (side,) = sessions.catalog(SessionCatalogQuery(context_source_session_ids={source})).entries
    assert sessions.view(source).session_id == source
    if scope_source == "canonical":

        def unexpected_catalog_read():
            raise AssertionError("Canonical removal must be independent of the catalog")

        monkeypatch.setattr(store, "read_catalog", unexpected_catalog_read)
    result = trash(source)
    assert set(result.session_ids) == {source, side.session_id}


@pytest.mark.parametrize("backend", ["files", "sqlite"])
def test_concurrent_removals_publish_separate_trees(tmp_path, backend, monkeypatch):
    store = (
        LocalSessionStore(tmp_path)
        if backend == "files"
        else SQLiteSessionStore(tmp_path / "ouro.db")
    )
    store.initialize()
    sessions = SessionService(store)
    roots = [sessions.create().session.session_id for _ in range(2)]
    sides = [
        sessions.create_side_conversation(root, "Explain").session.session_id for root in roots
    ]
    ready = Barrier(2)
    publish = store.trash_session_tree

    def publish_together(root_id, members, **options):
        ready.wait(timeout=10)
        return publish(root_id, members, **options)

    monkeypatch.setattr(store, "trash_session_tree", publish_together)
    with ThreadPoolExecutor(max_workers=2) as threads:
        results = list(threads.map(sessions.trash, roots))
    assert [set(result.session_ids) for result in results] == [
        {root, side} for root, side in zip(roots, sides, strict=True)
    ]
    assert results[0].trash_id != results[1].trash_id
    assert store.list_sessions() == []


def test_sqlite_snapshot_reads_finish_while_trash_waits_for_the_writer(tmp_path, monkeypatch):
    writer = SQLiteSessionStore(tmp_path / "ouro.db")
    remover = SQLiteSessionStore(writer.database)
    writer.initialize()
    sessions = SessionService(writer)
    source = sessions.create().session.session_id
    reading, attempted = Event(), Event()
    load_messages = sessions._load_messages
    resource_lock = remover._resource_lock

    def read_source(session_id):
        reading.set()
        assert attempted.wait(10)
        return load_messages(session_id)

    @contextmanager
    def lock_to_remove(session_id):
        lock = resource_lock(session_id)
        acquired = lock.acquire(timeout=0)
        attempted.set()
        if not acquired:
            assert lock.acquire(timeout=10)
        try:
            yield lock
        finally:
            lock.release()

    monkeypatch.setattr(sessions, "_load_messages", read_source)
    monkeypatch.setattr(remover, "_resource_lock", lock_to_remove)
    with ThreadPoolExecutor(max_workers=2) as pool:
        create = pool.submit(sessions.create_side_conversation, source, "During removal")
        assert reading.wait(10)
        trash = pool.submit(SessionService(remover).trash, source)
        side = create.result(timeout=15).session.session_id
        with pytest.raises(SessionBusyError, match="tree changed"):
            trash.result(timeout=15)
    assert set(sessions.trash_scope(source)[1]) == {source, side}


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ("files", "sqlite"))
async def test_stop_and_trash_aborts_live_tree_before_atomic_removal(
    tmp_path,
    backend: str,
) -> None:
    store = (
        LocalSessionStore(tmp_path / "files")
        if backend == "files"
        else SQLiteSessionStore(tmp_path / "sqlite" / "ouro.db")
    )
    store.initialize()
    sessions = SessionService(store)
    root = SessionRecord(
        session_id="ses_running_root",
        status="running",
        active_run_id="run_running_root",
        last_run_id="run_running_root",
    )
    run = RunRecord(
        run_id="run_running_root",
        session_id=root.session_id,
        status="running",
    )
    store.create_session(root)
    store.save_run(run)
    live_lock = store.acquire_session_lock(root.session_id, run.run_id)
    assert live_lock is not None

    async def release_after_abort() -> None:
        while store.load_run(root.session_id, run.run_id).status != "aborted":
            await asyncio.sleep(0.01)
        live_lock.release()

    owner = asyncio.create_task(release_after_abort())
    result = await sessions.stop_and_trash(root.session_id)
    await owner

    assert result.session_ids == (root.session_id,)
    with pytest.raises(FileNotFoundError):
        store.load_session_record(root.session_id)


@pytest.mark.parametrize("backend", ("files", "sqlite"))
def test_trash_orphan_subagent_removes_its_complete_root_tree(tmp_path, backend: str) -> None:
    store = (
        LocalSessionStore(tmp_path / "files")
        if backend == "files"
        else SQLiteSessionStore(tmp_path / "sqlite" / "ouro.db")
    )
    store.initialize()
    sessions = SessionService(store)
    root = SessionRecord(session_id="ses_orphan_root")
    child = SessionRecord(
        session_id="ses_orphan_child",
        session_kind="subagent",
        root_session_id=root.session_id,
        parent_session_id=root.session_id,
        delegation_id="dlg_missing",
    )
    store.create_session(root)
    store.create_session(child)

    result = sessions.trash(child.session_id)

    assert set(result.session_ids) == {root.session_id, child.session_id}
    assert store.list_sessions() == []
