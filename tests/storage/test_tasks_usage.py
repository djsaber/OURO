from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.delegation import DelegatedAuthority, DelegationRecord
from ouro.kernel.errors import ConflictError, MissingRecordError
from ouro.kernel.run import RunBudget, RunRecord
from ouro.kernel.schedule import TaskSchedule
from ouro.kernel.task import AgentTaskTarget, TaskExecution, TaskRecord
from ouro.kernel.usage import UsageEntry, UsageQuery


def test_delegation_idempotency_binds_parent_and_frozen_target(store, sid):
    run = store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
    d = DelegationRecord(
        sid,
        sid,
        run.run_id,
        "spawn",
        "review",
        {"agent_id": "r", "name": "Review", "description": "review"},
        budget=RunBudget(max_model_rounds=3),
        authority=DelegatedAuthority(workspace="/w", effective_tools=({"name": "Read"},)),
    )
    assert store.delegations.create_delegation(d) == d
    assert store.delegations.create_delegation(replace(d, delegation_id="second")) == d
    with pytest.raises(ConflictError):
        store.delegations.create_delegation(replace(d, task="another"))
    with pytest.raises(ConflictError):
        store.delegations.update_delegation(
            replace(d, authority=DelegatedAuthority()), expected_rev=0
        )
    changed = store.delegations.update_delegation(
        replace(d, child_session_id="reserved"), expected_rev=0
    )
    with pytest.raises(ConflictError):
        store.delegations.update_delegation(d, expected_rev=0)
    with pytest.raises(ConflictError):
        store.delegations.update_delegation(
            replace(changed, child_session_id="other"), expected_rev=1
        )
    assert store.delegations.find_by_idempotency(sid, "spawn") == changed
    assert store.delegations.get_delegation(d.delegation_id) == changed
    assert store.delegations.list_delegations(sid, parent_run_id=run.run_id) == [changed]
    assert store.delegations.find_by_idempotency("other", "spawn") is None


def test_atomic_task_claim_edit_settlement_and_audit(store, tmp_path):
    due = datetime(2026, 6, 1, 9, tzinfo=UTC)
    task = TaskRecord(
        "summarize",
        TaskSchedule("daily", due),
        AgentTaskTarget("report", "/w", "model"),
        next_run_at=due,
    )
    store.tasks.create_task(task)
    updated = store.tasks.save_task(replace(task, title="daily report"))
    with pytest.raises(ConflictError):
        store.tasks.save_task(task)
    claimed_at = due + timedelta(days=1000)
    barrier = Barrier(2)

    def claim(key):
        execution = TaskExecution(
            task.task_id,
            due,
            key,
            "run",
            status="running",
            task_revision=updated.revision,
            claimed_at=claimed_at,
        )
        with SQLiteStore(tmp_path) as writer:
            barrier.wait(5)
            try:
                writer.tasks.record_execution(execution)
            except ConflictError:
                return None
            return execution

    with ThreadPoolExecutor(2) as pool:
        winners = [e for e in pool.map(claim, ("one", "two")) if e]
    assert len(winners) == 1
    (active,) = winners
    store.tasks.record_execution(active)
    assert store.tasks.list_executions(task.task_id) == [replace(active, target=task.target)]
    store.tasks.record_execution(replace(active, cancel_requested=True))
    store.tasks.record_execution(replace(active, status="paused", awaiting_approval=True))
    assert store.tasks.list_executions(task.task_id)[0].cancel_requested
    current = store.tasks.get_task(task.task_id)
    assert current.next_run_at == claimed_at + timedelta(days=1)
    assert current.active_execution_id == active.execution_id
    with pytest.raises(ConflictError):
        store.tasks.delete_task(task.task_id)
    store.tasks.save_task(
        replace(current, enabled=False, target=replace(task.target, prompt="future"))
    )
    done = replace(active, status="completed", result={"summary": "done"})
    store.tasks.record_execution(done)
    store.tasks.record_execution(done)
    with pytest.raises(ConflictError):
        store.tasks.record_execution(replace(done, result={}))
    (last,) = store.tasks.list_tasks()
    assert (last.status, last.active_execution_id, last.last_execution_id) == (
        "paused",
        None,
        done.execution_id,
    )
    (settled,) = store.tasks.list_executions(task.task_id)
    assert settled.ended_at is not None
    assert settled == replace(
        done, target=task.target, cancel_requested=True, ended_at=settled.ended_at
    )
    store.tasks.delete_task(task.task_id)
    with pytest.raises(MissingRecordError):
        store.tasks.get_task(task.task_id)


def test_ledger_identity_price_coverage_and_half_open_periods(store, sid):
    at = datetime(2026, 1, 1, tzinfo=UTC)
    first = UsageEntry(
        "request",
        "p",
        "m",
        10,
        2,
        sid,
        "run1",
        sid,
        cost_microusd=5,
        cache_read_tokens=3,
        workspace="/w",
        billing_mode="usage_based",
        occurred_at=at,
    )
    store.usage.record_usage(first)
    store.usage.record_usage(replace(first, occurred_at=at + timedelta(seconds=1)))
    with pytest.raises(ConflictError):
        store.usage.record_usage(replace(first, workspace="/elsewhere"))
    second = replace(first, run_id="run2", cost_microusd=None)
    store.usage.record_usage(second)
    plugin = UsageEntry(
        "request", "p2", "other", 2, 4, purpose="plugin", owner_id="owner", occurred_at=at
    )
    store.usage.record_usage(plugin)
    end = at + timedelta(hours=1)
    store.usage.record_usage(replace(first, purpose="compaction", occurred_at=end))
    summary = store.usage.query_run_usage("run1")
    assert (summary.requests, summary.cost_microusd) == (2, 10)
    assert store.usage.query_session_tree_usage(sid).requests == 3
    report = store.usage.query_period_usage(UsageQuery(at, end))
    assert (report.totals.requests, report.totals.input_tokens, report.totals.output_tokens) == (
        3,
        22,
        8,
    )
    assert (report.totals.priced_requests, report.totals.cache_read_tokens) == (1, 6)
    assert report.by_model["p2", "other"].cost_microusd is None
    assert (
        store.usage.query_period_usage(UsageQuery(at, end, "p")).totals == report.by_model["p", "m"]
    )
    next_day = at + timedelta(days=1)
    store.usage.record_usage(replace(plugin, request_id="next", occurred_at=next_day))
    daily = store.usage.query_period_usage(UsageQuery(group_by="date"))
    assert list(daily.by_day) == ["2026-01-01", "2026-01-02"]
    assert (daily.totals.requests, daily.totals.input_tokens, daily.totals.cost_microusd) == (
        5,
        34,
        10,
    )
    assert daily.by_day["2026-01-02"].priced_requests == 0
    assert daily.by_day["2026-01-02"].cost_microusd is None
    assert store.usage.query_run_usage("missing").requests == 0
    with pytest.raises(ValueError, match="occurred_from must be earlier than occurred_to"):
        store.usage.query_period_usage(UsageQuery(end, at))
