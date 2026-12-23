import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.errors import ConflictError
from ouro.kernel.usage import UsageCorrection, UsageEntry, UsageSelection

START = datetime(2026, 7, 1, tzinfo=UTC)
ALL = UsageSelection()


def entry(index: int, model: str = "model-a") -> UsageEntry:
    return UsageEntry(
        f"request-{index}",
        "provider",
        model,
        index + 1,
        2,
        "session",
        f"run-{index}",
        "root",
        occurred_at=START + timedelta(days=index),
        endpoint_id="endpoint",
        run_kind="agent",
    )


def test_invoice_revision_and_filtered_reset_preserve_raw_consumption(tmp_path):
    first, second = entry(0), entry(1, "model-b")
    note = "first\u2028second\u2029third"
    with SQLiteStore(tmp_path) as store:
        ledger = store.usage
        ledger.record_usage(first)
        ledger.record_usage(second)
        original = ledger.list_entries(
            UsageSelection(matches={"model": ("model-a",)}), 1, None
        ).rows[0]
        updated = ledger.correct(original.entry_id, UsageCorrection(note, input_tokens=9))
        removed = ledger.reset(UsageSelection(matches={"model": ("model-b",)}), "clear model-b")
        assert removed.requests == 1 and removed.input_tokens + removed.output_tokens == 4
    with SQLiteStore(tmp_path) as store:
        ledger = store.usage
        assert ledger.list_entries(ALL, 2, None).rows == (updated,)
        assert updated.revision == 2 and updated.entry == replace(first, input_tokens=9)
        assert [event.kind for event in reversed(ledger.audit(10, None).rows)] == [
            "record",
            "record",
            "replace",
            "reset",
        ]
        assert ledger.get_entry(updated.entry_id).note == note
        assert ledger.query_run_usage("run-0").input_tokens == 1
        assert ledger.query_session_tree_usage("root").input_tokens == 3
        ledger.record_usage(replace(first, occurred_at=first.occurred_at + timedelta(hours=1)))
        assert ledger.get_entry(updated.entry_id) == updated
        with pytest.raises(ConflictError):
            ledger.record_usage(replace(first, input_tokens=99))


def test_retry_after_filtered_reset_does_not_restore_a_corrected_bill(tmp_path):
    selection = UsageSelection(matches={"model": ("model-a",)})
    original = entry(0)
    with SQLiteStore(tmp_path) as store:
        ledger = store.usage
        ledger.record_usage(original)
        ledger.record_usage(entry(1, "model-b"))
        [bill] = ledger.list_entries(selection, 1, None).rows
        ledger.correct(bill.entry_id, UsageCorrection("amend", input_tokens=9))
        assert ledger.reset(selection, "clear").input_tokens == 9
        ledger.record_usage(original)
        assert ledger.reset(selection, "repeat").requests == 0
        assert ledger.summarize(ALL, ()).totals.input_tokens == 2
        assert ledger.query_run_usage("run-0").input_tokens == 1
        assert [event.kind for event in ledger.audit(10, None).rows] == [
            "reset",
            "reset",
            "replace",
            "record",
            "record",
        ]


def test_concurrent_open_and_repeated_settlement_publish_once(tmp_path):
    def write(index):
        with SQLiteStore(tmp_path) as store:
            store.usage.record_usage(entry(index))

    with ThreadPoolExecutor(6) as workers:
        list(workers.map(write, [i % 8 for i in range(32)]))
    with SQLiteStore(tmp_path) as store:
        assert store.usage.audit(10, None).count == 8
        assert store.usage.summarize(ALL, ()).totals.input_tokens == sum(range(1, 9))


def test_equal_timestamp_page_cursor_remains_stable_across_writers(tmp_path):
    with SQLiteStore(tmp_path) as first, SQLiteStore(tmp_path) as second:
        for i in range(5):
            first.usage.record_usage(replace(entry(i), occurred_at=START))
        full = first.usage.list_entries(ALL, 10, None)
        head = first.usage.list_entries(ALL, 2, None)
        second.usage.record_usage(entry(9))
        assert head.next_cursor
        middle = second.usage.list_entries(ALL, 2, head.next_cursor)
        assert middle.next_cursor
        tail = first.usage.list_entries(ALL, 2, middle.next_cursor)
        assert head.rows + middle.rows + tail.rows == full.rows
        assert tail.next_cursor is None and tail.count == 6
        filtered = UsageSelection(START, START + timedelta(days=1), {"run": ("run-3",)})
        report = first.usage.summarize(filtered, ("date", "model"))
        assert report.groups["2026-07-01", "model-a"].input_tokens == 4


def test_independent_usage_group_has_no_run_and_reader_sees_committed_snapshot(tmp_path):
    plugin = UsageEntry("background", "provider", "model", 0, 0, purpose="plugin", owner_id="tools")
    with SQLiteStore(tmp_path) as writer, SQLiteStore(tmp_path) as reader:
        writer.usage.record_usage(plugin)
        with writer._db.transaction(write=True) as connection:
            connection.execute("UPDATE usage_entries SET input_tokens=99")
            original = reader.usage.summarize(
                UsageSelection(matches={"plugin": ("tools",)}), ("run",)
            )
            assert original.groups[None,].input_tokens == 0
            assert original.totals.requests == 1
        assert reader.usage.summarize(ALL, ()).totals.input_tokens == 99


@pytest.mark.parametrize("operation", ["record", "replace", "reset"])
def test_failed_publication_rolls_back_the_fact_and_bill(tmp_path, operation):
    with SQLiteStore(tmp_path) as store:
        ledger = store.usage
        ledger.record_usage(entry(0))
        [bill] = ledger.list_entries(ALL, 1, None).rows
        before = ledger.audit(10, None)
        with closing(sqlite3.connect(tmp_path / "ouro.db")) as connection, connection:
            connection.execute(
                "CREATE TRIGGER reject_audit BEFORE INSERT ON usage_audit "
                "BEGIN SELECT RAISE(ABORT,'audit unavailable'); END"
            )
        with pytest.raises(ConflictError, match="audit unavailable"):
            if operation == "record":
                ledger.record_usage(entry(1))
            elif operation == "replace":
                ledger.correct(bill.entry_id, UsageCorrection("update", output_tokens=14))
            else:
                ledger.reset(ALL, "reset")
        assert ledger.get_entry(bill.entry_id) == bill and ledger.audit(10, None) == before
        assert ledger.query_session_tree_usage("root").requests == 1
        assert ledger.summarize(ALL, ()).totals.input_tokens == 1


def test_usage_totals_respect_run_filter_and_page_limits(tmp_path):
    with SQLiteStore(tmp_path) as store:
        for i in range(5):
            store.usage.record_usage(entry(i))
        select = UsageSelection(matches={"run": ("run-3",), "billing_mode": ("unknown",)})
        assert store.usage.summarize(select, ()).totals.input_tokens == 4
        assert len(store.usage.list_entries(ALL, 2, None).rows) == 2
        assert len(store.usage.audit(3, None).rows) == 3
