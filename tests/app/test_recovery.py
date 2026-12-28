import asyncio
from dataclasses import replace

import pytest

from ouro.kernel.message import MessageRecord
from ouro.kernel.ports.extensions import HookRegistration
from ouro.kernel.ports.provider import StreamChunk
from ouro.kernel.ports.tools import ToolWait
from ouro.kernel.run import RunRecord
from ouro.kernel.session import QueuedInput
from ouro.kernel.tool import ToolDefinition, ToolOutcomeRecord

from .support import Runtime, Script, reply


async def test_abort_preserves_terminal_checkpoint_when_discarding_results(home):
    with home(Script()) as h:
        sid = h.create()
        run = h.store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
        terminal = replace(
            run.transition("terminated", termination_reason="aborted"),
            checkpoint={"rounds": 2, "submission": {"id": "sub", "turn_id": "t", "calls": []}},
        )
        async with h.engine.open_attempt(sid) as attempt:
            attempt.attach(run)
            await h.pipeline.settle_run(attempt, terminal=terminal)
        assert h.store.query.get_run(sid, run.run_id).checkpoint == {"rounds": 2}
        assert "submission" in terminal.checkpoint


@pytest.mark.parametrize("phase", ["request", "assistant", "model_tools"])
async def test_reopen_from_durable_response_boundary(home, phase):
    from ouro.kernel.submission import Submission
    from ouro.kernel.tool import ToolCallRecord

    with home(Script()) as h:
        sid = h.create()
        run = h.store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
        submission: dict[str, object] = {}
        if phase == "model_tools":
            blocks = [
                {"type": "tool_call", "name": "Read", "arguments": {}, "tool_call_id": "first"}
            ]
            message = MessageRecord("assistant", blocks, turn_id="request")
            plan = Submission.admit(
                (ToolCallRecord("request", "first", 0, "Read"),),
                {"Read": ToolDefinition("Read", "read")},
                1,
                message=message,
            )
            blocks[0]["batch_id"] = plan.calls[0].batch_id
            submission = plan.checkpoint(activations=[])
        else:
            message = MessageRecord("assistant", "saved", turn_id="request")
        run = replace(
            run,
            checkpoint=submission | {"phase": phase, "rounds": 1, "message_id": message.message_id},
        )
        h.store.ledger.commit_turn_step(sid, run, messages=() if phase == "request" else (message,))
    provider = Script(reply()) if phase == "model_tools" else Script()
    with home(provider) as h:
        h.host.tools["Read"] = ToolDefinition("Read", "read")
        observed = []

        async def finished(session, event):
            observed.append((event["status"], event["termination_reason"]))

        h.host.hooks = [HookRegistration("on_run_finished", "observer", finished)]
        end = await h.engine.resume(sid, run.run_id)
        assert observed == [("terminated", "failed") if phase == "request" else ("completed", None)]
        assert h.store.query.get_session(sid).state.active_run_id is None
        assert end.status == observed[0][0]
        assert len(h.runtime.invocations) == len(provider.requests) == int(phase == "model_tools")


async def test_reopen_queue_preserves_receipts_and_batches_by_driver(home):
    with home(Script()) as h:
        sid = h.create()
        h.sessions.archive(sid)
        for text in ("first", "second"):
            await h.sessions.enqueue(sid, QueuedInput({"text": text}))
    with home(Script(reply())) as h:
        h.pipeline.consume_all = lambda: True
        h.engine.recover_queue()
        h.engine.recover_queue()
        result = await asyncio.wait_for(h.engine.serve_one(), 3)
        assert result.origin == "follow_up"
        assert [m.content for m in h.store.query.list_messages(sid).messages] == [
            "first",
            "second",
            "done",
        ]
        assert not h.store.query.list_queued_inputs(sid)


async def test_steer_precedes_finish_and_follow_up_starts_another_run(home):
    entered = asyncio.Event()
    release = asyncio.Event()

    class Provider:
        async def stream(self, request):
            if not entered.is_set():
                entered.set()
                await release.wait()
            yield StreamChunk("text_delta", "reply")
            yield StreamChunk("done")

    with home(Provider()) as h:
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "start"}))
        first = asyncio.create_task(h.engine.serve_one())
        await asyncio.wait_for(entered.wait(), 3)
        await h.sessions.enqueue(sid, QueuedInput({"text": "later"}))
        await h.sessions.enqueue(sid, QueuedInput({"text": "now"}, mode="steer"))
        release.set()
        run = await first
        next_run = await asyncio.wait_for(h.engine.serve_one(), 3)
        messages = h.store.query.list_messages(sid).messages
        assert [m.content for m in messages] == ["start", "reply", "now", "reply", "later", "reply"]
        assert [m.run_id for m in messages] == [run.run_id] * 4 + [next_run.run_id] * 2


@pytest.mark.parametrize("supports,asks_again", [(False, False), (True, False), (True, True)])
async def test_unattended_approval_and_tool_resolution(home, supports, asks_again):
    from .support import tool_call

    class Ask(Runtime):
        async def invoke(self, session, call, *, answer):
            self.invocations.append((call, answer))
            if answer is None or asks_again:
                return ToolWait("waiting_user", {"request": {"question": "Proceed?"}})
            return ToolOutcomeRecord(
                call.batch_id, call.tool_call_id, call.attempt, {"received": answer}
            )

    # Unattended mode auto-declines required approvals instead of widening permissions.
    declined_runtime = Ask()
    declined_runtime.policy = "ask"
    with home(Script([tool_call("Ask"), StreamChunk("done")], reply()), declined_runtime) as h:
        sid = h.create()
        h.store.ledger.update_metadata(sid, meta={"unattended": True})
        h.host.tools["Ask"] = ToolDefinition(
            "Ask", "Ask a question", resumable=True, supports_unattended=supports
        )
        await h.sessions.enqueue(sid, QueuedInput({"text": "run"}))
        end = await h.engine.serve_one()
        assert end.status == "completed", end.error
        assert declined_runtime.invocations == []
        outcome = h.store.query.list_messages(sid).messages[-2].content[0]["result"]
        assert "Unattended mode is active" in outcome["error"]
        messages = h.store.query.list_messages(sid).messages
        assistant = next(
            m for m in reversed(messages) if m.role == "assistant" and isinstance(m.content, list)
        )
        [declined_call] = h.store.tool_history.list_calls(
            sid, end.run_id, assistant.message_id
        ).calls
        assert declined_call.host["error_code"] == "approval_unattended_declined"

    # Authorized resumable tools receive unattended resolution when supported.
    runtime = Ask()
    runtime.policy = "allow"
    with home(Script([tool_call("Ask"), StreamChunk("done")], reply()), runtime) as h:
        sid = h.create()
        h.store.ledger.update_metadata(sid, meta={"unattended": True})
        h.host.tools["Ask"] = ToolDefinition(
            "Ask", "Ask a question", resumable=True, supports_unattended=supports
        )
        await h.sessions.enqueue(sid, QueuedInput({"text": "run"}))
        end = await h.engine.serve_one()
        assert end.status == "completed", end.error
        assert len(runtime.invocations) == 1 + int(supports)
        outcome = h.store.query.list_messages(sid).messages[-2].content[0]["result"]
        if supports and not asks_again:
            assert outcome["received"]["kind"] == "unattended"
        else:
            assert outcome["error"] == "UserInputUnavailable"


async def test_cold_abort_settles_suspended_owner_without_invoking_its_tool(home):
    from .support import tool_call

    with home(Script([tool_call("Write"), StreamChunk("done")])) as h:
        h.host.tools["Write"] = ToolDefinition("Write", "change a file")
        h.runtime.policy = "ask"
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "run"}))
        wait = await h.engine.serve_one()
        assert wait.suspend_reason == "approval"
    with home(Script()) as h:
        ended = await h.engine.abort(sid, wait.run_id)
        assert ended.termination_reason == "aborted" and ended.abort_requested
        assert h.store.query.get_session(sid).state.active_run_id is None
        assert (await h.engine.abort(sid, wait.run_id)).run_id == wait.run_id
        assert not h.runtime.invocations


async def test_first_input_policy_precedes_session_publication(home):
    from ouro.kernel.errors import ConflictError
    from ouro.kernel.session import SessionListQuery, SessionMeta, SessionUiMeta

    async def policy(session, event):
        return (
            {"deny": "closed"}
            if event.get("text") == "blocked"
            else {"payload": {"text": "accepted"}}
        )

    with home(Script(reply())) as h:
        h.host.hooks = [HookRegistration("on_input", "policy", policy)]
        with pytest.raises(ConflictError, match="closed"):
            await h.sessions.create_with_input(
                SessionMeta(), SessionUiMeta(), QueuedInput({"text": "blocked"})
            )
        assert h.sessions.list(SessionListQuery()) == []
        created = await h.sessions.create_with_input(
            SessionMeta(), SessionUiMeta(), QueuedInput({"text": "start"})
        )
        run = await h.engine.serve_one()
        assert run.status == "completed"
        sid = created.meta.session_id
        assert h.store.query.list_messages(sid).messages[0].content == "accepted"
        assert h.sessions.update_ui(sid, {"title": "Review"}).title == "Review"
        assert h.sessions.update_meta(sid, {"approval_mode": "review"}).approval_mode == "review"
        assert h.sessions.get(sid).state.active_run_id is None


async def test_abort_waits_for_a_provider_that_handles_cancellation(home):
    entered = asyncio.Event()

    class Provider:
        async def stream(self, request):
            yield StreamChunk("text_delta", "partial")
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                yield StreamChunk("text_delta", "late")
                yield StreamChunk("done")

    with home(Provider()) as h:
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "start"}))
        worker = asyncio.create_task(h.engine.serve_one())
        await asyncio.wait_for(entered.wait(), 3)
        run_id = h.sessions.get(sid).state.active_run_id
        settled = await asyncio.wait_for(h.engine.abort(sid, run_id), 3)
        assert settled.termination_reason == "aborted" and settled.abort_requested
        with pytest.raises(asyncio.CancelledError):
            await worker
        assert h.store.query.list_messages(sid).messages[-1].content == "partial"
