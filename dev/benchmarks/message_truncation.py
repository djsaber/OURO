"""Measure the cost of removing a message suffix from a disposable session."""

from __future__ import annotations

import json
import statistics
import tempfile
from pathlib import Path
from time import perf_counter

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.message import MessageRecord
from ouro.kernel.run import RunRecord
from ouro.kernel.session import SessionMeta, SessionUiMeta


def measure(store: SQLiteStore, *, prefix_count: int, repeat: int = 5) -> dict[str, object]:
    timings = []
    for _ in range(repeat):
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        messages = tuple(
            MessageRecord("user" if index % 2 == 0 else "assistant", "Synthetic evidence. " * 20)
            for index in range(prefix_count + 2)
        )
        run = store.ledger.start_run(
            sid, RunRecord(sid, 0), messages=messages, consumed_input_ids=()
        )
        store.ledger.finish_run(sid, run.transition("completed"))
        start = perf_counter()
        cut = store.ledger.truncate_history(
            sid,
            before_message_id=messages[-2].message_id,
            expected_last_id=messages[-1].message_id,
        )
        timings.append((perf_counter() - start) * 1000)
        assert cut.removed_count == 2
    return {
        "retained_messages": prefix_count,
        "removed_messages": 2,
        "median_ms": round(statistics.median(timings), 3),
        "max_ms": round(max(timings), 3),
    }


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="ouro-truncation-") as directory:
        with SQLiteStore(Path(directory)) as store:
            for size in (100, 10000):
                print(json.dumps(measure(store, prefix_count=size)))


if __name__ == "__main__":
    main()
