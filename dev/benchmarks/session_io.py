"""Time native request persistence and TUI I/O on a running session, offline."""

import argparse
import asyncio
import base64
import json
import math
import os
import platform
import sqlite3
import tempfile
from collections import defaultdict
from contextlib import closing
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import patch

from ouro.bootstrap import build_engine
from ouro.kernel.context import CompactionRecord, RequestSettlement
from ouro.kernel.message import MessageRecord
from ouro.kernel.ports.provider import (
    ProviderStreamEvent,
)
from ouro.kernel.run import RunCheckpoint, RunRecord
from ouro.kernel.session import QueuedInput, SessionMeta, SessionUiMeta
from ouro.kernel.values import new_id
from ouro.server.client import EngineClient
from ouro.server.discovery import Endpoint
from ouro.server.http import EngineServer
from ouro.tui.runtime.client import HostClient


class Offline:
    input_modalities = frozenset({"image"})

    async def stream(self, request):
        yield ProviderStreamEvent("text_delta", text="OK")
        yield ProviderStreamEvent("done")


async def measure(home: Path, count: int, samples: int, *, media: bool = False) -> dict:
    times = defaultdict(list)

    def record(name, start):
        times[name].append(perf_counter_ns() - start)

    async with build_engine(home, providers={"default": lambda _: Offline()}) as engine:
        sessions = engine.sessions
        ledger = sessions.ledger
        sid = sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        messages = tuple(
            MessageRecord("assistant" if i % 2 else "user", f"{i:06d} " + "x" * 121)
            for i in range(count)
        )
        if media:
            for i in range(100):
                sessions.resources.put(sid, BytesIO(b"old"), name=str(i), media_type="text/plain")
            image = b"\x89PNG\r\n\x1a\n" + bytes(4096)
            ref = sessions.resources.put(
                sid, BytesIO(image), name="chart.png", media_type="image/png"
            )
            messages = tuple(
                replace(m, content=[{"type": "text", "text": m.content}]) for m in messages
            )
            question = replace(
                messages[-2],
                content=[*messages[-2].content, {"type": "image", "resource_id": ref.resource_id}],
                resource_ids=(ref.resource_id,),
            )
            messages = (*messages[:-2], question, messages[-1])
        # The two newest windows each contain 100 independent two-message runs.
        for batch in [
            messages[:-400],
            *(messages[i : i + 2] for i in range(count - 400, count, 2)),
        ]:
            run = ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=batch)
            ledger.finish_run(sid, run.transition("completed"))
        run = ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
        if media:
            for _ in range(samples + 1):
                item = QueuedInput({"text": "describe", "resource_ids": [ref.resource_id]})
                start = perf_counter_ns()
                receipt = await sessions.enqueue(sid, item)
                record("enqueue_attachment", start)
                assert receipt.input_id == item.input_id and receipt.status == "pending"
                assert sessions.cancel_input(sid, item.input_id)
        pipeline = engine.runs.pipeline
        async with engine.runs.open_attempt(sid) as attempt:
            attempt.attach(run)
            replies = []
            for index in range(samples + 1):
                start = perf_counter_ns()
                request = (await pipeline.prepare_turn(attempt)).request
                record("prepare_active", start)
                rid = request.header.request_id
                checkpoint = replace(run, checkpoint=RunCheckpoint(phase="request", request_id=rid))
                start = perf_counter_ns()
                ledger.commit_turn_step(sid, checkpoint, messages=(), request_header=request.header)
                record("write_request", start)
                start = perf_counter_ns()
                status = engine.inspect_context(sid, content=False)["context_status"]
                record("read_status", start)
                assert status["context_id"] == rid
                reply = MessageRecord("assistant", f"answer {index}", turn_id=rid)
                replies.append(reply)
                start = perf_counter_ns()
                ledger.commit_turn_step(
                    sid,
                    run,
                    messages=(reply,),
                    request_header=RequestSettlement(rid, None, reply.message_id, False),
                )
                record("settle_request", start)
            start = perf_counter_ns()
            preview = engine.inspect_context(sid)["provider_context"]["messages"]
            preview_ns = perf_counter_ns() - start
            assert [m["content"][0]["text"] for m in preview] == [
                m.text for m in (*messages, *replies[:-1])
            ]
            if media:
                assert preview[count - 2]["content"][1]["uri"] == (
                    "data:image/png;base64," + base64.b64encode(image).decode()
                )

            async with EngineServer(engine) as server:
                endpoint = Endpoint(os.getpid(), "127.0.0.1", server.port, server.token, "")
                async with EngineClient(endpoint, home=home) as client:
                    host = HostClient(client=client)
                    host.selection.session_id = sid
                    reader = await host.stream.observe(sid)
                    try:
                        for _ in range(samples + 1):
                            start = perf_counter_ns()
                            page = await host.sessions.history_window(
                                sid, before=count - 199, history_epoch=0
                            )
                            record("tui_page", start)
                            assert len(page.runs) == 100 and len(page.messages) == 200
                            assert page.messages[-1].message_id == messages[-201].message_id
                            iid = new_id()
                            start = perf_counter_ns()
                            await host.sessions.submit_input(sid, iid, {"text": "next"}, None)
                            current = (await anext(reader)).snapshot
                            record("tui_submit_to_snapshot", start)
                            assert current.queued_inputs[0].input_id == iid
                            assert current.messages == reader.initial_snapshot.messages
                            cancelled = await host.sessions.cancel_queued_user_input(iid)
                            refreshed = (await anext(reader)).snapshot
                            assert cancelled and not refreshed.queued_inputs
                    finally:
                        await host.stream.close()

            complete = (*messages, *replies)
            ledger.commit_compaction(
                sid,
                CompactionRecord(
                    sid,
                    0,
                    complete[-21].message_id,
                    "summary",
                    covered_message_count=len(complete) - 20,
                ),
            )
            for _ in range(samples + 1):
                start = perf_counter_ns()
                request = (await pipeline.prepare_turn(attempt)).request
                record("prepare_after_summary", start)
                assert [m.text for f in request.frames for m in f.messages] == [
                    "summary",
                    *(m.text for m in complete[-20:]),
                ]
        ledger.finish_run(sid, run.transition("completed"))
    db = home / "ouro.db"
    with closing(sqlite3.connect(db)) as conn:
        size = conn.execute(
            "SELECT sum(length(CAST(context_json AS BLOB))) FROM request_snapshots"
        ).fetchone()[0]
    return {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "messages": count,
        "media": media,
        "samples": samples,
        "warmups": 1,
        "request_json_bytes": size,
        "full_preview_once_ns": preview_ns,
        "first_prepare_ns": times["prepare_active"][0],
        "database_bytes": db.stat().st_size,
        "workloads": {
            key: {
                "samples_ns": values[1:],
                **{
                    f"p{p}_ns": sorted(values[1:])[math.ceil(samples * p / 100) - 1]
                    for p in (50, 95, 99)
                    if p <= 50 or samples >= 100
                },
                "max_ns": max(values[1:]),
            }
            for key, values in times.items()
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--messages", type=int, default=4096)
    parser.add_argument("--media", action="store_true", help="use text blocks and one image")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.messages < 400 or args.messages % 2 or args.samples < 1:
        parser.error("use an even history size >=400 and a positive sample count")
    with tempfile.TemporaryDirectory(prefix="ouro-session-io-") as directory:
        with patch.dict(os.environ, {"USERPROFILE": directory, "HOME": directory}):
            result = asyncio.run(
                measure(Path(directory) / "engine", args.messages, args.samples, media=args.media)
            )
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
