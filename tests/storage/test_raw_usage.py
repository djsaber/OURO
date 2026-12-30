import multiprocessing
import os
from dataclasses import replace

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.delegation import DelegationRecord
from ouro.kernel.run import RunCheckpoint, RunRecord
from ouro.kernel.session import SessionMeta, SessionUiMeta
from ouro.kernel.usage import UsageCorrection
from tests.storage.test_usage_ledger import ALL, entry


def record_reports(home, index, ready, release):
    with SQLiteStore(home) as store:
        ready.put(index)
        if not release.wait(20):
            raise TimeoutError("Peer did not reach the write boundary")
        store.usage.record_usage(entry(0))
        store.usage.record_usage(replace(entry(index + 1), run_id="run-0"))


@pytest.mark.parametrize("hidden", [False, True])
def test_processes_settle_duplicate_and_distinct_requests_exactly_once(tmp_path, hidden):
    with SQLiteStore(tmp_path) as store:
        store.usage.record_usage(entry(0))
        if hidden:
            store.usage.reset(ALL, "Close period")
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Queue(), ctx.Event()
    processes = [
        ctx.Process(target=record_reports, args=(tmp_path, i, ready, release)) for i in range(2)
    ]
    try:
        for process in processes:
            process.start()
        assert {ready.get(timeout=20), ready.get(timeout=20)} == {0, 1}
        release.set()
        for process in processes:
            process.join(20)
            assert process.exitcode == 0
    finally:
        release.set()
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(10)
        ready.close()
        ready.join_thread()
    with SQLiteStore(tmp_path) as store:
        raw = store.usage.query_run_usage("run-0")
        assert (raw.requests, raw.input_tokens, raw.output_tokens) == (3, 6, 6)
        assert store.usage.summarize(ALL, ()).totals.requests == (2 if hidden else 3)
        assert store.usage.audit(10, None).count == (4 if hidden else 3)


def crash_before_audit(home):
    with SQLiteStore(home) as store:
        store._db._conn.create_function("interrupt_writer", 0, lambda: os._exit(23))
        store._db._conn.execute(
            "CREATE TEMP TRIGGER crash BEFORE INSERT ON usage_audit "
            "BEGIN SELECT interrupt_writer(); END"
        )
        store.usage.record_usage(entry(0))


def test_process_exit_inside_publication_leaves_no_partial_raw_or_billed_entry(tmp_path):
    process = multiprocessing.get_context("spawn").Process(
        target=crash_before_audit, args=(tmp_path,)
    )
    process.start()
    process.join(20)
    try:
        assert process.exitcode == 23
    finally:
        if process.is_alive():
            process.terminate()
            process.join(10)
    with SQLiteStore(tmp_path) as store:
        assert not store.usage.query_run_usage("run-0").requests
        assert not store.usage.summarize(ALL, ()).totals.requests
        assert not store.usage.audit(10, None).rows
        store.usage.record_usage(entry(0))
        assert store.usage.query_run_usage("run-0").requests == 1


def test_child_coverage_is_independent_of_parent_reports_and_invoice_edits(tmp_path):
    with SQLiteStore(tmp_path) as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        parent = store.ledger.start_run(
            sid,
            RunRecord(sid, 0, checkpoint=RunCheckpoint(**{"rounds": 1})),
            consumed_input_ids=(),
            messages=(),
        )
        link = store.delegations.create_delegation(
            DelegationRecord(
                sid,
                sid,
                parent.run_id,
                "spawn",
                "review",
                {"agent_id": "review", "name": "Review", "description": "Review documents."},
                child_session_id="child",
            )
        )
        store.ledger.create_session(
            SessionMeta("child", "subagent", sid, sid, link.delegation_id), SessionUiMeta()
        )
        child = store.ledger.start_run(
            "child",
            RunRecord("child", 0, checkpoint=RunCheckpoint(**{"rounds": 1})),
            consumed_input_ids=(),
            messages=(),
        )
        first = replace(entry(0), session_id=sid, root_session_id=sid, run_id=parent.run_id)
        store.usage.record_usage(first)
        store.usage.record_usage(replace(first, request_id="another"))
        assert not store.usage.tree_consumption(parent.run_id, tokens=True).usage_known
        store.usage.record_usage(
            replace(first, session_id="child", run_id=child.run_id, input_tokens=0, output_tokens=0)
        )
        raw = store.usage.tree_consumption(parent.run_id, tokens=True)
        assert raw.usage_known and (raw.rounds, raw.input_tokens, raw.output_tokens) == (2, 2, 4)
        item = store.usage.list_entries(ALL, 1, None).rows[0]
        store.usage.correct(item.entry_id, UsageCorrection("Invoice correction", output_tokens=40))
        store.usage.reset(ALL, "Close period")
        assert store.usage.tree_consumption(parent.run_id, tokens=True) == raw
