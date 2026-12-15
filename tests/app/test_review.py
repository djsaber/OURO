import asyncio
from contextlib import suppress

import pytest

from ouro.app.execution.tools import ToolBatchExecutor
from ouro.kernel.driver import DriverFinished, ModelOutputRejected
from ouro.kernel.ports.extensions import HookRegistration
from ouro.kernel.ports.provider import StreamChunk
from ouro.kernel.run import RunRecord
from ouro.kernel.session import QueuedInput
from ouro.kernel.tool import ToolDefinition

from .support import Runtime, Script, reply, tool_call


@pytest.mark.parametrize("enabled", [True, False])
async def test_passive_hooks_ignore_delta_bursts_and_read_only_for_registered_events(home, enabled):
    with home(Script()) as h:
        sid = h.create()
        seen = []

        async def capture(session, event):
            seen.append(event["kind"])

        if enabled:
            h.host.hooks = [HookRegistration("on_event", "observer", capture)]
        reads = []
        h.store._db._conn.set_trace_callback(
            lambda sql: reads.append(sql) if sql.startswith("SELECT") else None
        )
        with h.events.session(sid) as channel:
            worker = asyncio.create_task(h.sessions.observe_hooks(sid))
            try:
                await asyncio.sleep(0)
                if not enabled:
                    assert not reads
                reads.clear()
                for _ in range(100):
                    for kind in ("text_delta", "reasoning_delta", "tool_call_delta"):
                        channel.publish(kind, {})
                await asyncio.sleep(0)
                assert not reads
                channel.publish("state", {"status": "idle"})
                await asyncio.sleep(0)
                assert seen == (["snapshot", "state"] if enabled else [])
                assert bool(reads) == enabled
            finally:
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker


def test_second_observer_gets_authoritative_memory_snapshot(home):
    with home(Script()) as h, h.events.session("s") as channel:
        channel.run_id = "current"
        channel.set_state({"status": "running", "active_run_id": "current"})
        with h.events.subscribe("s", {"status": "idle", "active_run_id": "stale"}) as observer:
            snapshot = observer.get_nowait()
            assert snapshot.run_id == channel.run_id == "current"
            assert snapshot.payload["status"] == "running"


async def test_driver_rejects_entire_out_of_scope_tool_frame(home):
    chunks = [
        StreamChunk("text_delta", "discard"),
        tool_call("Read", "r"),
        tool_call("Write", "w", 1),
        StreamChunk("done"),
    ]

    async def driver(ctx, resume):
        with pytest.raises(ModelOutputRejected, match="Write"):
            await ctx.request_model(tools=("Read",))
        response = await ctx.request_model(tools=())
        return DriverFinished(response.text, response.response_id)

    with home(Script(chunks, reply())) as h:
        h.host.tools = {n: ToolDefinition(n, n) for n in ("Read", "Write")}
        h.host.drivers["select"] = driver
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        run = await h.engine.run_next(sid, driver_id="select")
        assert run.status == "completed", run.error
        msgs = h.store.query.list_messages(sid).messages
        assert [m.role for m in msgs] == ["user", "harness", "assistant"]
        assert "Write" in msgs[1].content and "discard" not in msgs[1].content
        assert not h.runtime.invocations


@pytest.mark.parametrize("output", ["", "reasoning"])
async def test_failed_request_records_only_observed_output(home, output):
    chunks = ([StreamChunk("reasoning_delta", output)] if output else []) + [
        StreamChunk("error", "offline")
    ]
    with home(Script(chunks)) as h:
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        end = await h.engine.serve_one()
        assert end.termination_reason == "failed"
        assert h.store.query.get_latest_request(sid).run_id == end.run_id
        msgs = h.store.query.list_messages(sid).messages
        assert [m.role for m in msgs] == (["user", "assistant"] if output else ["user"])
        if output:
            assert msgs[-1].meta["incomplete"] and msgs[-1].reasoning_text == output


async def test_abort_rereads_after_terminal_commit_wins(home, monkeypatch):
    with home(Script()) as h:
        sid = h.create()
        run = h.store.ledger.start_run(sid, RunRecord(sid, 0), messages=(), consumed_input_ids=())
        original = h.store.ledger.commit_turn_step
        signals = []
        monkeypatch.setattr(h.events, "abort", lambda *ids: signals.append(ids))

        def race(session_id, record, **kwargs):
            assert signals == [(sid, run.run_id)]
            h.store.ledger.finish_run(sid, run.transition("completed"))
            return original(session_id, record, **kwargs)

        monkeypatch.setattr(h.store.ledger, "commit_turn_step", race)
        assert (await h.engine.abort(sid, run.run_id)).status == "completed"


async def test_serial_siblings_check_permission_after_acquiring_slot(home):
    class Revoke(Runtime):
        async def invoke(self, session, call, *, answer):
            await asyncio.sleep(0)
            self.policy = "deny"
            return await super().invoke(session, call, answer=answer)

    with home(
        Script([tool_call("Op", "a"), tool_call("Op", "b", 1), StreamChunk("done")], reply()),
        Revoke(),
    ) as h:
        h.pipeline.tools = ToolBatchExecutor(
            h.store.ledger, h.store.query, h.runtime, h.store.tool_history, max_concurrency=1
        )
        h.host.tools["Op"] = ToolDefinition("Op", "op")
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        end = await h.engine.serve_one()
        assert end.status == "completed", end.error
        assert [c.tool_call_id for c, _ in h.runtime.invocations] == ["a"]
        assert (
            h.store.query.list_messages(sid).messages[-2].content[0]["result"]["error"]
            == "permission denied"
        )
