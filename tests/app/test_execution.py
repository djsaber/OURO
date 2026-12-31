import asyncio
import sqlite3
from contextlib import closing

import pytest

from ouro.kernel.context import ContextBudget
from ouro.kernel.ports.provider import ProviderStreamEvent, ProviderUsage, ToolCallDelta
from ouro.kernel.ports.tools import ToolWait
from ouro.kernel.session import QueuedInput
from ouro.kernel.tool import ToolDefinition, ToolOutcomeRecord
from tests.app.support import ModelStub

from .support import Runtime, Script, reply, tool_call


async def test_two_subscribers_recover_live_text_without_storage_writes(home, tmp_path):
    reached = asyncio.Event()
    release = asyncio.Event()
    finish = asyncio.Event()
    emitted = asyncio.Event()

    class Provider(ModelStub):
        async def stream(self, request):
            yield ProviderStreamEvent("reasoning_delta", reasoning_content="think")
            yield ProviderStreamEvent("text_delta", text="part ")
            reached.set()
            await release.wait()
            for word in ["one", " two", " three"]:
                yield ProviderStreamEvent("text_delta", text=word)
            for _ in range(32):
                yield ProviderStreamEvent("reasoning_delta", reasoning_content=".")
            emitted.set()
            await finish.wait()
            yield ProviderStreamEvent("done", usage=ProviderUsage(4, 3))

    with home(Provider()) as h:
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "ask"}))
        # Streaming text remains transient until the provider completes.
        with h.sessions.observe(sid, capacity=1) as slow:
            run_task = asyncio.create_task(h.engine.serve_one())
            await asyncio.wait_for(reached.wait(), 5)
            with h.sessions.observe(sid) as fast:
                initial = fast.get_nowait()
                assert initial.payload["stream"]["text"] == "part "
                assert initial.payload["stream"]["reasoning"] == "think"
                assert slow.get_nowait().payload["stream"] == initial.payload["stream"]
                assert [m.role for m in h.store.query.list_messages(sid).messages] == ["user"]
                with closing(sqlite3.connect(tmp_path / "ouro.db")) as reader:
                    before = reader.execute("PRAGMA data_version").fetchone()
                    release.set()
                    await asyncio.wait_for(emitted.wait(), 5)
                    assert reader.execute("PRAGMA data_version").fetchone() == before
                    finish.set()
                    result = await run_task
                    assert result.status == "completed", result.error
                    assert reader.execute("PRAGMA data_version").fetchone() != before
                assert slow.get_nowait().payload["status"] == "idle"
                observed = []
                while not fast.empty():
                    event = fast.get_nowait()
                    if event.kind == "text_delta":
                        observed.append(event.payload["text"])
                assert "".join(observed) == "one two three"
        msg = h.store.query.list_messages(sid).messages[-1]
        assert msg.content == "part one two three" and msg.reasoning_text.startswith("think")
        assert h.store.usage.query_run_usage(result.run_id).input_tokens == 4


async def test_interleaved_tool_fragments_survive_snapshot_and_execute_in_index_order(home):
    partial, resume = asyncio.Event(), asyncio.Event()

    class Provider(ModelStub):
        async def stream(self, request):
            if resume.is_set():
                yield ProviderStreamEvent("text_delta", text="done")
            else:
                for index in (1, 0):
                    yield ProviderStreamEvent(
                        "tool_call_delta",
                        tool_call_delta=ToolCallDelta(
                            index=index,
                            name_delta="Pro",
                            id_delta="call",
                            arguments_delta='{"value":"',
                        ),
                    )
                partial.set()
                await resume.wait()
                for index in (0, 1):
                    yield ProviderStreamEvent(
                        "tool_call_delta",
                        tool_call_delta=ToolCallDelta(
                            index=index,
                            name_delta="be",
                            id_delta=str(index),
                            arguments_delta=str(index) + '"}',
                        ),
                    )
            yield ProviderStreamEvent("done")

    with home(Provider()) as h:
        h.host.tools = {"Probe": ToolDefinition("Probe", "probe")}
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "ask"}))
        task = asyncio.create_task(h.engine.serve_one())
        try:
            await asyncio.wait_for(partial.wait(), 5)
            with h.sessions.observe(sid) as updates:
                calls = updates.get_nowait().payload["stream"]["tool_calls"]
        finally:
            resume.set()
            result = await task
        assert result.status == "completed", result.error
        assert calls == [
            {"index": index, "name": "Pro", "id": "call", "arguments": '{"value":"'}
            for index in (0, 1)
        ]
        assert [(call.tool_call_id, call.arguments) for call, _ in h.runtime.invocations] == [
            ("call0", {"value": "0"}),
            ("call1", {"value": "1"}),
        ]


@pytest.mark.parametrize("cancel", [False, True])
async def test_interruption_commits_partial_once_and_releases_lease(home, cancel):
    partial = asyncio.Event()

    class Provider(ModelStub):
        async def stream(self, request):
            yield ProviderStreamEvent("text_delta", text="partial")
            partial.set()
            if cancel:
                await asyncio.Event().wait()
            raise OSError("connection lost")

    with home(Provider()) as h:
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "one"}))
        task = asyncio.create_task(h.engine.serve_one())
        await asyncio.wait_for(partial.wait(), 5)
        if cancel:
            rid = h.store.query.get_session(sid).state.active_run_id
            assert h.events.abort(sid, rid)
            with pytest.raises(asyncio.CancelledError):
                await task
            run = h.store.query.get_run(sid, rid)
        else:
            run = await task
        assert run.termination_reason == ("aborted" if cancel else "failed")
        msg = h.store.query.list_messages(sid).messages[-1]
        assert msg.content == "partial" and msg.meta.incomplete
        assert h.store.query.get_latest_request(sid) is not None
        assert h.host.leases == 0


async def test_approval_and_answer_resume_across_independent_engines(home):
    class Ask(Runtime):
        async def invoke(self, session, call, *, answer):
            self.invocations.append((call, answer))
            if answer is None:
                return ToolWait("waiting_user", {"question": "Continue?"})
            return ToolOutcomeRecord(
                call.batch_id, call.tool_call_id, call.attempt, {"answer": answer["value"]}
            )

    runtime = Ask()
    runtime.policy = "ask"
    definition = ToolDefinition("Ask", "ask", resumable=True)
    with home(Script([tool_call("Ask"), ProviderStreamEvent("done")]), runtime) as h:
        sid = h.create()
        h.host.tools["Ask"] = definition
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        run = await h.engine.serve_one()
        assert run.suspend_reason == "approval", run.error
        assert runtime.invocations == []
    with home(Script(), runtime) as h:
        h.host.tools["Ask"] = definition
        with h.sessions.observe(sid) as observer:
            initial = observer.get_nowait().payload
            assert initial["reason"] == "approval"
            assert initial["tools"][0]["name"] == "Ask"
        waiting = await h.engine.resume(
            sid,
            run.run_id,
            expected_call=h.store.query.get_active_tool_batch(sid, run.run_id).calls[0],
            answers={"call": {"approved": True}},
        )
        assert waiting.suspend_reason == "user_input", waiting.error
    with home(Script(reply()), runtime) as h:
        h.host.tools["Ask"] = definition
        with h.sessions.observe(sid) as observer:
            initial = observer.get_nowait().payload
            assert initial["reason"] == "user_input"
            assert initial["tools"][0]["interaction"]["question"] == "Continue?"
        finished = await h.engine.resume(
            sid,
            run.run_id,
            expected_call=h.store.query.get_active_tool_batch(sid, run.run_id).calls[0],
            answers={"call": {"value": "yes"}},
        )
        assert finished.status == "completed", finished.error
        assert [a for _, a in runtime.invocations] == [None, {"value": "yes"}]
        assert [m.role for m in h.store.query.list_messages(sid).messages] == [
            "user",
            "assistant",
            "tool_result",
            "assistant",
        ]


async def test_permission_revocation_blocks_an_approved_call(home):
    with home(Script([tool_call("Write"), ProviderStreamEvent("done")], reply())) as h:
        h.host.tools["Write"] = ToolDefinition("Write", "write")
        h.runtime.policy = "ask"
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "change"}))
        waiting = await h.engine.serve_one()
        h.runtime.policy = "deny"
        result = await h.engine.resume(
            sid,
            waiting.run_id,
            expected_call=h.store.query.get_active_tool_batch(sid, waiting.run_id).calls[0],
            answers={"call": {"approved": True}},
        )
        assert result.status == "completed", result.error
        assert not h.runtime.invocations
        msg = h.store.query.list_messages(sid).messages[-2]
        assert msg.content[0]["result"]["error"] == "permission denied"


@pytest.mark.parametrize("exclusive", [False, True])
async def test_concurrent_batch_publishes_in_source_order(home, exclusive):
    second = asyncio.Event()

    class Concurrent(Runtime):
        async def invoke(self, session, call, *, answer):
            if call.seq == 0:
                await asyncio.wait_for(second.wait(), 3)
            else:
                second.set()
            return await super().invoke(session, call, answer=answer)

    runtime = Concurrent()
    with home(
        Script([tool_call("A", "a"), tool_call("B", "b", 1), ProviderStreamEvent("done")], reply()),
        runtime,
    ) as h:
        h.host.tools = {
            "A": ToolDefinition(
                "A", "first", batch_behavior="exclusive" if exclusive else "parallel"
            ),
            "B": ToolDefinition("B", "second", batch_behavior="parallel"),
        }
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "two calls"}))
        done = await h.engine.serve_one()
        assert done.status == "completed", done.error
        assert [c.tool_name for c, _ in runtime.invocations] == ([] if exclusive else ["B", "A"])
        results = [
            m.content[0]
            for m in h.store.query.list_messages(sid).messages
            if m.role == "tool_result"
        ]
        assert [r["name"] for r in results] == ["A", "B"]
        assert [r["is_error"] for r in results] == [exclusive] * 2


@pytest.mark.parametrize("max_concurrency", [1, 2, None])
async def test_mixed_exclusive_batch_rejects_all_calls_before_start(home, max_concurrency):
    from ouro.app.execution.tools import ToolBatchExecutor

    script = Script(
        [tool_call("Enter", "first"), tool_call("Write", "second", 1), ProviderStreamEvent("done")],
        reply(),
    )
    with home(script) as h:
        sid = h.create()
        h.host.tools["Enter"] = ToolDefinition("Enter", "Enter mode", batch_behavior="exclusive")
        h.host.tools["Write"] = ToolDefinition("Write", "Write data")
        h.pipeline.tools = ToolBatchExecutor(
            h.store.ledger,
            h.store.query,
            h.runtime,
            h.store.tool_history,
            max_concurrency=max_concurrency,
        )
        await h.sessions.enqueue(sid, QueuedInput({"text": "Enter and write."}))
        result = await h.engine.serve_one()
        assert result.status == "completed" and not h.runtime.invocations
        messages = h.store.query.list_messages(sid).messages
        rows = [m.content[0] for m in messages if m.role == "tool_result"]
        assert [row["tool_call_id"] for row in rows] == ["first", "second"]
        assert all(row["is_error"] and "exclusive" in row["result"]["error"] for row in rows)


async def test_long_tool_run_compacts_between_decisions_and_preserves_history(home):
    calls = [[tool_call("Read", f"call-{i}"), ProviderStreamEvent("done")] for i in range(4)]
    script = Script(*calls, reply("Finished."))
    script.context_budget = ContextBudget(100_000)
    with home(script) as h:
        sid = h.create()
        h.host.tools["Read"] = ToolDefinition("Read", "Read data")
        h.context.needs_compaction = lambda request: len(script.requests) == 2
        await h.sessions.enqueue(sid, QueuedInput({"text": "Inspect four items."}))
        ended = await h.engine.serve_one()
        assert ended.status == "completed", ended.error
        assert len(script.requests) == 5 and len(h.runtime.invocations) == 4
        [compaction] = h.store.query.list_compactions(sid)
        # Check both the first request after compaction and subsequent history reloads.
        for request in script.requests[2:]:
            summary = request.frames[0].messages[0]
            assert summary.role == "harness"
            assert summary.meta.semantic_tag == "conversation-summary"
            assert summary.content == compaction.summary
        before = h.store.query.list_messages(sid).messages
        receipts = [m for m in before if m.role == "tool_result"]
        assert len(receipts) == 4 and before[-1].text == "Finished."
        assert compaction.through_message_id == receipts[0].message_id
        # The second exchange shares a frame with the summary. All later frames fit.
        manual, compacted = await h.engine.compact(sid)
        assert manual.status == "completed" and compacted is not None
        assert compacted.previous_id == compaction.compaction_id
        assert compacted.through_message_id == receipts[1].message_id
        assert h.store.query.list_messages(sid).messages == before
