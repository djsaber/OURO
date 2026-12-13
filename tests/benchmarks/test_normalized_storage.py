"""Compare storage boundaries on the same machine, outside pytest and coverage for timing."""

import argparse
import json
import math
import platform
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunRecord
from ouro.kernel.session import SessionMeta, SessionUiMeta


def sample(home: Path) -> dict[str, int]:
    body = "x" * 128
    pages: list[tuple[MessageRecord, ...]] = []
    start = perf_counter_ns()
    with SQLiteStore(home) as store:
        store.ledger.create_session(SessionMeta(), SessionUiMeta())
        empty = perf_counter_ns() - start
        messages = tuple(MessageRecord("user", body) for _ in range(1000))
        start = perf_counter_ns()
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=messages)
        write = perf_counter_ns() - start
        before = None
        start = perf_counter_ns()
        while True:
            page = store.query.list_messages(sid, before_seq=before, limit=100)
            pages.append(page.messages)
            before = page.next_before_seq
            if before is None:
                break
        read = perf_counter_ns() - start
        pages.reverse()
        expected = [m.message_id for m in messages]
    assert [len(p) for p in pages] == [100] * 10
    assert [m.message_id for p in pages for m in p] == expected
    return {
        "cold_store_and_first_session": empty,
        "persist_1000_messages": write,
        "page_1000_messages": read,
    }


def test_storage_workloads(tmp_path):
    sample(tmp_path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--samples", type=int, default=100)
    args = parser.parse_args()
    if args.samples < 100:
        parser.error("P99 requires at least 100 samples")
    results: dict[str, dict[str, list[int]]] = {}
    for i in range(args.samples + 1):
        with TemporaryDirectory(prefix="ouro-storage-") as temp:
            row = sample(Path(temp))
        if i:
            for name, ns in row.items():
                results.setdefault("normalized", {}).setdefault(name, []).append(ns)
    report = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "samples": args.samples,
        "warmups": 1,
        "backends": {
            b: {
                k: {
                    "samples_ns": v,
                    **{
                        f"p{p}_ns": sorted(v)[math.ceil(len(v) * p / 100) - 1] for p in (50, 95, 99)
                    },
                }
                for k, v in metrics.items()
            }
            for b, metrics in results.items()
        },
    }
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
