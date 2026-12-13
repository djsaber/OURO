"""Measure selected resource reads using disposable target-format sessions."""

from __future__ import annotations

import argparse
import json
import platform
import statistics
import tempfile
import time
import tracemalloc
from io import BytesIO
from pathlib import Path

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.session import SessionMeta, SessionUiMeta


def experiment(root: Path, count: int, size: int, repeat: int) -> None:
    with SQLiteStore(root) as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        for index in range(count):
            store.resources.put(sid, BytesIO(b"seed"), name=str(index), media_type="text/plain")
        ref = store.resources.put(
            sid, BytesIO(b"a" * size), name="selected", media_type="application/octet-stream"
        )
        rows = []
        for _ in range(repeat):
            tracemalloc.start()
            try:
                start = time.perf_counter()
                with store.resources.open(sid, ref.resource_id) as stream:
                    first = stream.read(24)
                    stream.seek(-24, 2)
                    last = stream.read(24)
                elapsed = time.perf_counter() - start
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            assert first == last == b"a" * 24
            rows.append({"seconds": elapsed, "peak_bytes": peak})
        result = {
            "old_resources": count,
            "selected_bytes": size,
            "window_bytes": 48,
            "samples": rows,
            "median_seconds": statistics.median(row["seconds"] for row in rows),
        }
        print(json.dumps(result), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=7)
    parser.add_argument("--old-counts", type=int, nargs="+", default=[0, 1000, 10000])
    parser.add_argument(
        "--sizes", type=int, nargs="+", default=[4096, 4 * 1024 * 1024, 64 * 1024 * 1024]
    )
    args = parser.parse_args()
    if args.repeat < 1 or min(args.old_counts) < 0 or min(args.sizes) < 48:
        parser.error("repeat must be positive, counts non-negative and sizes at least 48")
    print(
        json.dumps(
            {
                "python": platform.python_version(),
                "platform": platform.platform(),
                "repeat": args.repeat,
                "cache": "OS cache uncontrolled; synthetic setup excluded from timing",
                "memory": "tracemalloc allocation peak; excludes native SQLite and OS caches",
            }
        ),
        flush=True,
    )
    scenarios = {(count, args.sizes[0]) for count in args.old_counts}
    scenarios.update((args.old_counts[0], size) for size in args.sizes)
    for count, size in sorted(scenarios):
        with tempfile.TemporaryDirectory(prefix="ouro-resource-bench-") as temporary:
            experiment(Path(temporary), count, size, args.repeat)


if __name__ == "__main__":
    main()
