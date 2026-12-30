"""Offline engine workloads. Run as a module for serial, uninstrumented timing."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import platform
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path
from time import perf_counter_ns
from typing import cast

from ouro.adapters.plugins.host import ExtensionHost
from ouro.bootstrap import build_engine
from ouro.kernel.message import MessageRecord
from ouro.kernel.ports.provider import (
    ProviderStreamEvent,
    ToolCallDelta,
)
from ouro.kernel.run import RunRecord
from ouro.kernel.session import QueuedInput, SessionMeta, SessionUiMeta

_PROBE = """from ouro.sdk.plugins import Capabilities, Command, PluginRegistration, Result, Tool

def register(context):
    enabled = False
    async def arm(session, argument):
        nonlocal enabled
        enabled = True
        return Result("armed")
    async def probe(call):
        return Result("ok", {"index": call.arguments["index"]})
    def tools():
        return (Tool("StageZeroProbe", "Read probe", probe,
                     parameters={"type":"object","properties":{"index":{"type":"integer"}}},
                     effect="read_only"),) if enabled else ()
    return PluginRegistration(Capabilities(commands=(Command("arm","Enable probe",arm),),
                                           dynamic_tools=tools))
"""


class TenRounds:
    def __init__(self) -> None:
        self.calls = 0

    async def stream(self, request):
        index = self.calls
        self.calls += 1
        if index < 10:
            yield ProviderStreamEvent(
                "tool_call_delta",
                tool_call_delta=ToolCallDelta(
                    index=0,
                    id_delta=f"probe_{index}",
                    name_delta="StageZeroProbe",
                    arguments_delta=json.dumps({"index": index}),
                ),
            )
        else:
            yield ProviderStreamEvent("text_delta", text="finished")
        yield ProviderStreamEvent("done")


async def sample(home: Path) -> dict[str, int]:
    provider = TenRounds()
    started = perf_counter_ns()
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        session = engine.sessions.create(SessionMeta(), SessionUiMeta())
        startup = perf_counter_ns() - started
        assert session.state.status == "idle" and session.state.last_message_id is None
        sid = session.meta.session_id
        package = home / "probe"
        package.mkdir()
        (package / "plugin.py").write_text(_PROBE, encoding="utf8")
        host = engine.plugins.host
        assert {p["name"] for p in engine.plugins.installed() if p["enabled"]} == {
            "goal",
            "plan",
            "agent_context",
        }
        engine.plugins.install(package, "benchmark")
        await engine.plugins.configure("benchmark", enabled=True)
        with closing(host.snapshot()) as previous:
            assert "StageZeroProbe" not in previous.tools
            await engine.plugins.command(sid, "arm")
            started = perf_counter_ns()
            current_host = cast(ExtensionHost, host)
            current_host.invalidate_tools()
            with closing(host.snapshot()) as current:
                snapshot = perf_counter_ns() - started
                assert "StageZeroProbe" in current.tools
            assert "StageZeroProbe" not in previous.tools

        history = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        messages = tuple(MessageRecord("user", "x" * 128) for _ in range(1000))
        engine.sessions.ledger.start_run(
            history, RunRecord(history, 0), consumed_input_ids=(), messages=messages
        )
        pages = []
        cursor = None
        started = perf_counter_ns()
        for _ in range(10):
            page = engine.sessions.query.list_messages(history, before_seq=cursor, limit=100)
            pages.append(page)
            cursor = page.next_before_seq
        paging = perf_counter_ns() - started
        assert cursor is None and [len(p.messages) for p in pages] == [100] * 10
        assert [m.message_id for p in reversed(pages) for m in p.messages] == [
            m.message_id for m in messages
        ]

        started = perf_counter_ns()
        await engine.sessions.enqueue(sid, QueuedInput({"text": "Run ten probes"}))
        run = await engine.serve_one()
        rounds = perf_counter_ns() - started
        assert run is not None and run.status == "completed", run
        transcript = engine.sessions.query.list_messages(sid).messages
        assert transcript[-1].content == "finished" and provider.calls == 11
        indices = []
        for message in transcript:
            if message.role == "tool_result":
                assert isinstance(message.content, list)
                outcome = message.content[0]["result"]
                assert isinstance(outcome, dict)
                structured = outcome["structured"]
                assert isinstance(structured, dict)
                indices.append(structured["index"])
        assert indices == list(range(10))
    return {
        "empty_session": startup,
        "ten_tool_rounds": rounds,
        "page_1000_messages": paging,
        "rebuild_plugin_snapshot": snapshot,
    }


async def measure(count: int) -> dict:
    samples: dict[str, list[int]] = {}
    for i in range(count + 1):
        with tempfile.TemporaryDirectory(prefix="ouro-engine-") as temp:
            row = await sample(Path(temp))
        if i:  # Exclude one complete warm-up.
            for name, duration in row.items():
                samples.setdefault(name, []).append(duration)
    digest = hashlib.sha256()
    for source in sorted(Path("ouro").rglob("*")):
        if source.is_file() and "__pycache__" not in source.parts:
            digest.update(source.as_posix().encode() + b"\0")
            digest.update(hashlib.sha256(source.read_bytes()).digest())
    return {
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        "ouro_worktree_sha256": digest.hexdigest(),
        "platform": platform.platform(),
        "cpu": platform.processor(),
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "backend": "normalized_sqlite",
        "samples": count,
        "warmups": 1,
        "workloads": {
            name: {
                "samples_ns": values,
                **{
                    f"p{p}_ns": sorted(values)[math.ceil(count * p / 100) - 1] for p in (50, 95, 99)
                },
            }
            for name, values in samples.items()
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--compare", type=Path, help="Fail if any latency P95/P99 increases.")
    args = parser.parse_args()
    if args.samples < 100:
        parser.error("Use at least 100 observations for the P99 baseline.")
    baseline = json.loads(args.compare.read_text(encoding="utf-8")) if args.compare else None
    report = asyncio.run(measure(args.samples))
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if baseline is not None:
        if baseline["workloads"].keys() != report["workloads"].keys():
            parser.exit(1, "Workload sets differ.\n")
        for name, values in report["workloads"].items():
            for metric in ("p95_ns", "p99_ns"):
                if values[metric] > baseline["workloads"][name][metric]:
                    parser.exit(1, f"{name} {metric} exceeds baseline.\n")


if __name__ == "__main__":
    main()
