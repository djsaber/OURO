"""Catalog paging, damaged entries and transactionally consistent counts."""

import io
from contextlib import closing
from dataclasses import asdict
from datetime import timedelta

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.delegation import DelegationRecord
from ouro.kernel.errors import ConflictError
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunRecord
from ouro.kernel.session import SessionCatalogIssue, SessionListQuery, SessionMeta, SessionUiMeta
from ouro.kernel.values import now


def test_older_store_keeps_run_order_when_the_clock_moves_backwards(tmp_path):
    with SQLiteStore(tmp_path) as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        with store._db.transaction(write=True) as db:
            db.execute("DROP INDEX runs_session")
            db.execute("CREATE INDEX runs_session ON runs(session_id,created_at DESC)")
        for kind, age in (("agent", 0), ("agent", 1), ("compaction", 2)):
            run = RunRecord(sid, 0, kind=kind, created_at=now() - timedelta(days=age))
            active = store.ledger.start_run(sid, run, consumed_input_ids=(), messages=())
            store.ledger.finish_run(sid, active.transition("completed"))
            if kind == "agent":
                latest_agent = run.run_id
    with SQLiteStore(tmp_path) as reopened:
        assert reopened.query.get_run(sid).run_id == latest_agent
        [summary] = reopened.query.list_sessions(SessionListQuery())
        assert summary.recent_run_id == run.run_id and summary.run_count == 3
        with reopened._db.transaction() as db:
            assert [r["name"] for r in db.execute("PRAGMA index_info(runs_session)")] == [
                "session_id"
            ]


@pytest.mark.parametrize("model", [None, "unavailable/endpoint"])
def test_indexed_catalog_uses_one_statement_and_bounds_the_preview(store, model):
    sid = store.ledger.create_session(
        SessionMeta(model_route=model), SessionUiMeta("Project")
    ).meta.session_id
    run = store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
    long = "Visible progress " * 20
    store.ledger.commit_turn_step(
        sid,
        run,
        messages=(
            MessageRecord("user", "historical-needle"),
            MessageRecord(
                "assistant",
                [
                    {
                        "type": "tool_call",
                        "name": "Read",
                        "arguments": {"path": "private-argument"},
                    },
                    {"type": "text", "text": long},
                ],
            ),
        ),
    )
    statements = []
    with store._db.transaction() as db:
        db.set_trace_callback(statements.append)
    try:
        [row] = store.query.list_sessions(SessionListQuery())
    finally:
        with store._db.transaction() as db:
            db.set_trace_callback(None)
    assert sum("FROM sessions s" in statement for statement in statements) == 1
    assert (row.catalog_status, row.active_run_id, row.message_count) == ("active", run.run_id, 2)
    assert row.meta.model_route == model
    assert row.last_message_preview == long[:159].rstrip() + "…"
    assert all(s not in str(asdict(row)) for s in ("private-argument", "historical-needle"))


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("tags_json", "{}"),
        ("tags_json", "{"),
        ("reasoning_json", "null"),
        ("created_at", "damaged"),
    ],
)
def test_damaged_child_preserves_identity_and_healthy_page_neighbors(store, sid, column, value):
    run = store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
    link = DelegationRecord(
        sid,
        sid,
        run.run_id,
        "read",
        "inspect",
        {"agent_id": "reader", "name": "Reader", "description": "read"},
        child_session_id="child",
    )
    store.delegations.create_delegation(link)
    child = store.ledger.create_session(
        SessionMeta(
            session_id="child",
            kind="subagent",
            root_session_id=sid,
            parent_session_id=sid,
            delegation_id=link.delegation_id,
        ),
        SessionUiMeta("Child"),
    ).meta.session_id
    store.ledger.update_metadata(sid, ui={"tags": ("visible",)})
    with store._db.transaction(write=True) as db:
        db.execute(f"UPDATE sessions SET {column}=? WHERE session_id=?", (value, child))
    rows = {r.session_id: r for r in store.query.list_sessions(SessionListQuery())}
    issue = rows[child]
    assert isinstance(issue, SessionCatalogIssue) and issue.catalog_error
    assert (issue.title, issue.session_kind, issue.root_session_id) == ("Child", "subagent", sid)
    assert rows[sid].title == "A session"
    assert [
        r.session_id for r in store.query.list_sessions(SessionListQuery(tags=("visible",)))
    ] == [sid]
    with pytest.raises((TypeError, ValueError)):
        store.query.get_session(child)


def test_committed_counts_survive_rollback_reopen_and_export(tmp_path):
    with SQLiteStore(tmp_path / "source") as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        for i in range(20):
            run = store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
            msg = MessageRecord("assistant", f"reply {i}")
            store.ledger.finish_run(sid, run.transition("completed"), messages=(msg,))
        file = store.resources.put(sid, io.BytesIO(b"file"), name="note", media_type="text/plain")
        with pytest.raises(ConflictError):
            store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=(msg,))
        with store.query.export_session_bundle(sid) as archive:
            data = archive.read()
    with (
        SQLiteStore(tmp_path / "source") as reopened,
        SQLiteStore(tmp_path / "destination") as restored,
    ):
        with closing(io.BytesIO(data)) as archive:
            restored.query.import_session_bundle(archive)
        for storage in (reopened, restored):
            [row] = storage.query.list_sessions(SessionListQuery())
            assert (row.message_count, row.run_count, row.resource_count) == (20, 20, 1)
            assert row.last_message_preview == "reply 19"
            assert row.active_run_id is None and row.recent_run_id == run.run_id
            with storage.resources.open(sid, file.resource_id) as stream:
                assert stream.read() == b"file"
