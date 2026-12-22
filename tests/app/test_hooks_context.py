import asyncio
import sqlite3
from contextlib import closing

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.app.context.inspection import inspect_request
from ouro.app.extensions import SessionMode
from ouro.kernel.context import CompactionRecord, ContextBudget, ModelRequestHeader
from ouro.kernel.driver import DriverFinished, DriverSuspended
from ouro.kernel.errors import ConflictError
from ouro.kernel.message import MessageRecord
from ouro.kernel.ports.extensions import HookRegistration, SessionModeSpec
from ouro.kernel.ports.provider import ProviderUsage, StreamChunk
from ouro.kernel.provider_input import provider_message
from ouro.kernel.run import RunBudget, RunRecord
from ouro.kernel.session import QueuedInput
from ouro.kernel.tool import ToolCallRecord, ToolDefinition
from ouro.kernel.values import now

from .support import Script, reply, tool_call


async def test_model_switch_keeps_checkpoint_message_and_usage_consistent(home):
    first = Script([tool_call("Check"), StreamChunk("done")])
    first.model_identity = {"provider_id": "old", "endpoint_id": "old-endpoint", "model_id": "a"}
    second = Script(
        [
            StreamChunk("text_delta", "Complete"),
            StreamChunk("done", detail={"provider": "new"}, usage=ProviderUsage(4, 2)),
        ]
    )
    second.model_identity = {"model_id": "b"}
    with home(first) as h:

        async def switch_model(session, payload):
            h.host.provider = second

        h.host.hooks = [HookRegistration("after_tool_call", "test", switch_model)]
        h.host.tools = {"Check": ToolDefinition("Check", "check")}
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "Check."}))
        run = await h.engine.serve_one()
        assert run.status == "completed", run.error
        messages = [m for m in h.store.query.list_messages(sid).messages if m.role == "assistant"]
        status = h.context.inspect(sid, content=False)["context_status"]
        for record in (run.checkpoint, messages[-1].meta["model_response"], status):
            assert record["provider_id"] == "new"
            assert record["model_id"] == "b"
            assert record.get("endpoint_id") is None
        assert messages[0].meta["model_response"]["endpoint_id"] == "old-endpoint"


async def test_route_change_during_compaction_applies_to_next_request(home):
    original = Script(reply("First"), reply("Second"))
    original.context_budget = ContextBudget(100_000)
    replacement = Script(reply("Third"))
    with home(original) as h:
        sid = h.create()
        compact = h.host.compact

        async def switch_route(request):
            h.host.provider = replacement
            return await compact(request)

        h.host.compact = switch_route
        h.context.needs_compaction = lambda _: len(original.requests) == 1
        for text in ("first", "second", "third"):
            await h.sessions.enqueue(sid, QueuedInput({"text": text}))
            run = await h.engine.serve_one()
            assert run.status == "completed", run.error
            if text == "second":
                assert h.host.compactions
                assert len(original.requests) == 2 and not replacement.requests
        assert len(replacement.requests) == 1


@pytest.mark.parametrize("summarized", [False, True])
async def test_sparse_history_preserves_message_order_in_request_preview(
    home, tmp_path, summarized
):
    with home(Script()) as h:
        sid = h.create()
        messages = (
            MessageRecord("user", "first"),
            MessageRecord("assistant", "stable"),
            MessageRecord("user", "after gap"),
            MessageRecord("user", "open"),
        )
        run = h.store.ledger.start_run(
            sid, RunRecord(sid, 0), consumed_input_ids=(), messages=messages
        )
        with closing(sqlite3.connect(tmp_path / "ouro.db")) as db, db:
            db.execute("UPDATE messages SET seq=seq+100 WHERE session_id=? AND seq>2", (sid,))
        if summarized:
            h.store.ledger.commit_compaction(
                sid, CompactionRecord(sid, 0, messages[0].message_id, "earlier")
            )
        async with h.engine.open_attempt(sid) as attempt:
            attempt.attach(run)
            await h.pipeline.prepare_turn(attempt)
            h.store.ledger.commit_turn_step(
                sid, run, messages=(MessageRecord("assistant", "continued"),)
            )
            request = (await h.pipeline.prepare_turn(attempt)).request
            fresh = (await h.context.prepare(h.sessions.get(sid), attempt.snapshot)).request
            assert request.header.context == fresh.header.context
            if summarized:
                summary, *spans = request.header.context["manifest"]["messages"]
                assert summary["literal"]["role"] == "harness"
                assert all("message_id" in span for span in spans)
            h.store.ledger.commit_turn_step(sid, run, messages=(), request_header=request.header)
            full = h.context.inspect(sid, content=True)
            status = h.context.inspect(sid, content=False)
            assert status == {"context_status": full["context_status"]}
            preview = full["provider_context"]
            assert [m["content"][0]["text"] for m in preview["messages"]] == [
                "earlier" if summarized else "first",
                "stable",
                "after gap",
                "open",
                "continued",
            ]


async def test_growing_request_matches_fresh_input_through_tools_and_summary(home, tmp_path):
    with home(Script()) as h:
        sid = h.create()
        initial = tuple(MessageRecord("user", str(i)) for i in range(105))
        run = h.store.ledger.start_run(
            sid, RunRecord(sid, 0), consumed_input_ids=(), messages=initial
        )
        call = MessageRecord(
            "assistant",
            [{"type": "tool_call", "tool_call_id": "id", "name": "read", "arguments": {}}],
            turn_id="turn",
        )
        note = MessageRecord("harness", "keep after result", turn_id="turn")
        receipt = MessageRecord(
            "tool_result",
            [{"type": "tool_result", "tool_call_id": "id", "name": "read", "result": "ok"}],
            turn_id="turn",
        )
        async with h.engine.open_attempt(sid) as attempt:
            attempt.attach(run)
            for additions in ((), (call, note), (receipt,)):
                h.store.ledger.commit_turn_step(sid, run, messages=additions)
                request = (await h.pipeline.prepare_turn(attempt)).request
                fresh = (await h.context.prepare(h.sessions.get(sid), attempt.snapshot)).request
                assert request.frames == fresh.frames
                assert request.header.context == fresh.header.context
            expected = [provider_message(m) for f in request.frames for m in f.messages]
            assert expected[-1]["content"][0]["text"] == note.content
            h.store.ledger.commit_turn_step(sid, run, messages=(), request_header=request.header)
            h.store.ledger.commit_compaction(
                sid, CompactionRecord(sid, 0, initial[-1].message_id, "earlier turns")
            )
            compacted = (await h.pipeline.prepare_turn(attempt)).request
            assert [m.content for f in compacted.frames for m in f.messages] == [
                "earlier turns",
                call.content,
                receipt.content,
                note.content,
            ]
        h.store.ledger.finish_run(
            sid,
            run.transition("completed"),
            messages=(MessageRecord("assistant", "later response"),),
        )
    with home(Script()) as h:
        with (
            h.store.query.export_session_bundle(sid) as bundle,
            SQLiteStore(tmp_path / "copy") as copy,
        ):
            copy.query.import_session_bundle(bundle)
            preview = inspect_request(copy.query, copy.resources, sid, content=True)
            assert preview["provider_context"]["messages"] == expected


def test_legacy_request_preview_preserves_literal_and_projected_content(home):
    with home(Script()) as h:
        sid = h.create()
        message = MessageRecord("user", "original")
        run = h.store.ledger.start_run(
            sid, RunRecord(sid, 0), consumed_input_ids=(), messages=(message,)
        )
        literal = provider_message(MessageRecord("system", "summary"))
        item = {
            "message_id": message.message_id,
            "role": "user",
            "content": [0],
            "semantic_tag": "original_tag",
            "semantic_attributes": {},
        }
        context = {
            "previous_id": None,
            "metrics": {},
            "manifest": {"messages": [{"literal": literal}, item]},
        }
        h.store.ledger.commit_turn_step(
            sid, run, messages=(), request_header=ModelRequestHeader("old", "default", context)
        )
        preview = inspect_request(h.store.query, h.store.resources, sid, content=True)
        assert preview["provider_context"]["messages"] == [
            literal,
            provider_message(message) | {"semantic_tag": "original_tag"},
        ]


async def test_system_prompt_spacing_without_skills_preserves_internal_formatting(home):
    async def prefix(session, payload):
        return {"prefix": "\r\n    indented\n\n\nnext paragraph\r\n"}

    with home(Script()) as h:
        sid = h.create()
        h.context.agent_prompt = "Instructions\r\n\r\n\r\n"
        h.context.workspace_skills = lambda workspace, declared: ()
        h.host.hooks = [HookRegistration("before_model_request", "owner", prefix)]
        async with h.engine.open_attempt(sid) as attempt:
            turn = await h.context.prepare(
                h.sessions.get(sid), attempt.snapshot, prompt="\n\nDriver instructions"
            )
        assert turn.request.system_prompt == (
            "Instructions\n\n    indented\n\n\nnext paragraph\n\nDriver instructions"
        )


async def test_mode_context_in_summary_is_not_delivered_again(home):
    async def context(session, payload):
        return {"context": "mode instructions"}

    with home(Script(reply(), reply())) as h:
        sid = h.create()
        h.host.modes["goal"] = SessionModeSpec("goal", "owner", "primary")
        h.host.hooks = [
            HookRegistration("before_model_request", "owner", context, when_mode="goal")
        ]
        async with h.engine.open_attempt(sid) as attempt:
            session = h.sessions.get(sid)
            mode = SessionMode.mutation(attempt.snapshot, session, "owner", "goal", {})
            SessionMode.commit(h.store.ledger, h.store.query, session, (mode,))
        await h.sessions.enqueue(sid, QueuedInput({"text": "first"}))
        assert (await h.engine.serve_one()).status == "completed"
        messages = h.store.query.list_messages(sid).messages
        assert messages[-2].content == "mode instructions"
        # The new mode message has no history sequence until it is read back.
        user, mode_item = h.host.provider.requests[0].header.context["manifest"]["messages"]
        assert user["message_id"] == messages[0].message_id
        assert mode_item["literal"] == provider_message(messages[-2])
        preview = h.context.inspect(sid, content=True)["provider_context"]["messages"]
        assert preview == [provider_message(m) for m in messages[:-1]]
        h.store.ledger.commit_compaction(
            sid, CompactionRecord(sid, 0, messages[-1].message_id, "summary")
        )
        await h.sessions.enqueue(sid, QueuedInput({"text": "second"}))
        assert (await h.engine.serve_one()).status == "completed"
        request = h.host.provider.requests[-1]
        assert [m.content for f in request.frames for m in f.messages] == ["summary", "second"]


async def test_compaction_skips_only_the_active_summary_not_a_plugin_with_the_same_tag(home):
    with home(Script()) as h:
        sid = h.create()
        note = MessageRecord(
            "harness", "plugin note", meta={"semantic_tag": "conversation-summary"}
        )
        run = h.store.ledger.start_run(
            sid,
            RunRecord(sid, 0),
            consumed_input_ids=(),
            messages=(note, MessageRecord("user", "latest")),
        )
        h.store.ledger.finish_run(sid, run.transition("completed"))

        _, first = await h.engine.compact(sid)
        assert first is not None and first.through_message_id == note.message_id
        [source] = h.host.compactions[0].header.context["manifest"]["messages"]
        assert source["message_id"] == note.message_id
        skipped, second = await h.engine.compact(sid)
        assert skipped.status == "completed" and second is None
        assert len(h.host.compactions) == 1


async def test_modes_hook_order_and_single_prefix_for_model_and_compaction(home):
    async def prefix(session, payload):
        return {"prefix": "mode instructions"}

    async def update(session, payload):
        return {"mode_id": "goal", "state": {"steps": 1}}

    async def input_hook(session, payload):
        return {"payload": payload | {"text": "accepted input"}}

    async def next_input(session, payload):
        return {"next_input": {"text": "follow up"}}

    with home(Script([tool_call("Check"), StreamChunk("done")], reply(), reply())) as h:
        h.host.tools["Check"] = ToolDefinition("Check", "check")
        h.host.modes["goal"] = SessionModeSpec("goal", "owner", "primary")
        h.host.modes["plan"] = SessionModeSpec("plan", "other", "primary")
        sid = h.create()
        session = h.store.query.get_session(sid)
        with h.engine.events.session(sid):
            async with h.engine.open_attempt(sid) as attempt:
                mode = SessionMode.mutation(attempt.snapshot, session, "owner", "goal", {})
                SessionMode.commit(h.store.ledger, h.store.query, session, (mode,))
                with pytest.raises(ConflictError):
                    SessionMode.commit(h.store.ledger, h.store.query, session, (mode,))
                with pytest.raises(ConflictError):
                    SessionMode.mutation(attempt.snapshot, session, "other", "goal", None)
                with pytest.raises(ConflictError):
                    SessionMode.commit(
                        h.store.ledger,
                        h.store.query,
                        h.store.query.get_session(sid),
                        (SessionMode.mutation(attempt.snapshot, session, "other", "plan", {}),),
                    )
        h.host.hooks = [
            HookRegistration("before_model_request", "owner", prefix, when_mode="goal"),
            HookRegistration("after_tool_call", "owner", update, when_mode="goal"),
            HookRegistration("on_input", "owner", input_hook),
            HookRegistration("on_run_finished", "owner", next_input),
        ]
        await h.sessions.enqueue(sid, QueuedInput({"text": "original"}))
        done = await h.engine.serve_one()
        assert done.status == "completed", done.error
        assert h.store.query.get_session(sid).modes.modes[0].state == {"steps": 1}
        assert h.store.query.list_messages(sid).messages[0].content == "accepted input"
        assert h.store.query.list_queued_inputs(sid)[0].payload["text"] == "follow up"
        expected = h.host.provider.requests[0].system_prompt
        assert "mode instructions" in expected and "Review code" in expected
        h.context.needs_compaction = lambda request: True
        h.host.hooks.pop()
        assert (await h.engine.serve_one()).status == "completed"
        (auto,) = h.host.compactions
        assert auto.system_prompt == expected
        h.context.needs_compaction = None
        h.host.provider.rounds.append(reply("Latest reply"))
        await h.sessions.enqueue(sid, QueuedInput({"text": "Current question"}))
        assert (await h.engine.serve_one()).status == "completed"
        await h.engine.compact(sid)
        assert h.host.compactions[-1].system_prompt == expected
        assert len(h.store.query.list_compactions(sid)) == 2


async def test_driver_checkpoint_budget_and_approved_programmatic_call(home):
    async def driver(context, resume):
        if resume:
            assert resume.checkpoint == {"step": "after"}
            assert resume.results[0].result == {"content": "Act"}
            return DriverFinished("finished")
        result = await context.execute_tools(
            (ToolCallRecord("batch", "one", 0, "Act"),), checkpoint={"step": "after"}
        )
        assert result.suspended
        return DriverSuspended()

    with home(Script()) as h:
        sid = h.create()
        h.host.drivers["workflow"] = driver
        h.host.tools["Act"] = ToolDefinition("Act", "act")
        h.runtime.policy = "approval"
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        run = await h.engine.run_next(sid, driver_id="workflow")
        assert run.suspend_reason == "approval"
        complete = await h.engine.resume(
            sid,
            run.run_id,
            expected_call=h.store.query.get_active_tool_batch(sid, run.run_id).calls[0],
            answers={"one": {"approved": True}},
        )
        assert complete.status == "completed", complete.error
        assert "results" not in h.store.query.get_run(sid, run.run_id).checkpoint

        async def continue_turn(session, payload):
            return {"allow_finish": False}

        h.host.hooks = [HookRegistration("on_turn_complete", "owner", continue_turn)]
        h.host.provider = Script(reply())
        await h.sessions.enqueue(sid, QueuedInput({"text": "budget"}))
        stopped = await h.engine.run_next(sid, budget=RunBudget(max_model_rounds=1))
        assert stopped.termination_reason == "paused" and stopped.error == "model_rounds"


async def test_failed_driver_keeps_batch_until_recovered(home):
    async def driver(context, resume):
        if resume is None:
            await context.execute_tools((ToolCallRecord("b", "c", 0, "Read"),), checkpoint="done")
            raise RuntimeError("interrupted after publication")
        assert resume.checkpoint == "done" and resume.results[0].result == {"content": "Read"}
        return DriverFinished("recovered")

    with home(Script()) as h:
        sid = h.create()
        h.host.tools["Read"] = ToolDefinition("Read", "read")
        h.host.drivers["workflow"] = driver
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        run = await h.engine.run_next(sid, driver_id="workflow")
        assert run.termination_reason == "failed"
    with home(Script()) as h:
        h.host.drivers["workflow"] = driver
        recovered = await h.engine.run_next(sid, continuation_epoch=0)
        assert recovered.status == "completed", recovered.error
        assert "results" not in recovered.checkpoint
        assert not h.runtime.invocations


async def test_crash_after_start_never_replays_tool(home):
    with home(Script()) as h:
        sid = h.create()
        run = h.store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
        call = ToolCallRecord("batch", "id", 0, "Write", status="running", started_at=now())
        h.store.ledger.commit_tool_batch(sid, run, calls=(call,), outcomes=())
    with home(Script()) as h:
        h.host.tools["Write"] = ToolDefinition("Write", "write")
        end = await h.engine.resume(sid, run.run_id)
        assert end.termination_reason == "failed" and "unknown outcome" in end.error
        assert not h.runtime.invocations
        batch = h.store.query.get_active_tool_batch(sid, run.run_id)
        assert batch.recovery_state(batch.calls[0]) == "unknown_outcome"


async def test_session_fifo_is_serial_while_other_sessions_make_progress(home):
    entered = asyncio.Event()
    release = asyncio.Event()
    seen = []

    class Provider:
        async def stream(self, request):
            text = request.frames[-1].messages[-1].content
            seen.append(text)
            if text == "first":
                entered.set()
                await release.wait()
            yield StreamChunk("text_delta", str(text))
            yield StreamChunk("done")

    with home(Provider()) as h:
        sid, other = h.create(), h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "first"}))
        active = asyncio.create_task(h.engine.serve_one())
        await asyncio.wait_for(entered.wait(), 5)
        await h.sessions.enqueue(sid, QueuedInput({"text": "second"}))
        await h.sessions.enqueue(other, QueuedInput({"text": "other"}))
        assert (await asyncio.wait_for(h.engine.serve_one(), 5)).status == "completed"
        assert seen == ["first", "other"]
        queued = asyncio.create_task(h.engine.serve_one())
        release.set()
        assert all(run.status == "completed" for run in await asyncio.gather(active, queued))
        assert seen == ["first", "other", "second"]


async def test_read_only_observer_is_independent_of_execution(home):
    entered = asyncio.Event()

    async def observe(session, payload):
        entered.set()
        await asyncio.Event().wait()

    with home(Script(reply())) as h:
        sid = h.create()
        h.host.hooks = [HookRegistration("on_event", "auditor", observe)]
        observer = asyncio.create_task(h.sessions.observe_hooks(sid))
        await asyncio.wait_for(entered.wait(), 5)
        try:
            await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
            assert (await asyncio.wait_for(h.engine.serve_one(), 5)).status == "completed"
        finally:
            observer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await observer


@pytest.mark.parametrize("invoke_tool", [False, True])
async def test_driver_final_handle_identifies_the_current_text_reply(home, invoke_tool):
    async def driver(context, resume):
        response = await context.request_model()
        if invoke_tool:
            await context.execute_tools(
                (ToolCallRecord("batch", "id", 0, "Read"),), checkpoint="next"
            )
        return DriverFinished(response.text, response.response_id)

    with home(Script(reply("selected"))) as h:
        sid = h.create()
        h.host.drivers["workflow"] = driver
        h.host.tools["Read"] = ToolDefinition("Read", "read")
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        run = await h.engine.run_next(sid, driver_id="workflow")
        messages = h.store.query.list_messages(sid).messages
        assert [m.content for m in messages if m.role == "assistant"] == ["selected"]
        if invoke_tool:
            assert run.termination_reason == "failed"
            assert messages[-1].content[0]["producer"] == "driver"
            assert messages[-1].content[0]["driver_id"] == "workflow"
        else:
            assert run.status == "completed", run.error
