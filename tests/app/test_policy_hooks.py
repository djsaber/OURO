"""Admission, permission and turn decisions at the public hook boundary."""

import asyncio
from contextlib import closing

import pytest

from ouro.app.extensions import HookRunner
from ouro.kernel.errors import ConflictError
from ouro.kernel.ports.extensions import HookRegistration
from ouro.kernel.ports.provider import ProviderStreamEvent
from ouro.kernel.session import QueuedInput
from ouro.kernel.tool import ToolDefinition

from .support import Script, reply, tool_call


async def test_admission_denial_short_circuits_in_owner_and_priority_order(home):
    calls = []

    def track(name, result):
        async def invoke(session, payload):
            calls.append(name)
            return result

        return invoke

    with home(Script()) as h:
        sid = h.create()
        h.host.hooks = [
            HookRegistration("on_input", "z", track("last", None), 20),
            HookRegistration("on_input", "b", track("deny", {"deny": "closed"}), 10),
            HookRegistration("on_input", "a", track("allow", None), 10),
        ]
        with pytest.raises(ConflictError, match="closed"):
            await h.sessions.enqueue(sid, QueuedInput({"text": "input"}))
        assert calls == ["allow", "deny"] and not h.store.query.list_queued_inputs(sid)


@pytest.mark.parametrize("failure", ["timeout", "exception", "invalid"])
@pytest.mark.parametrize("point", ["on_input", "before_tool_call", "on_turn_complete"])
async def test_callback_failure_cannot_admit_input_start_tools_or_finish(home, point, failure):
    async def broken(session, payload):
        if failure == "timeout":
            await asyncio.Event().wait()
        if failure == "exception":
            raise ValueError("token=sample-private")
        return "invalid"

    provider = Script([tool_call("Act"), ProviderStreamEvent("done")], reply())
    with home(provider) as h:
        sid = h.create()
        h.host.tools["Act"] = ToolDefinition("Act", "Act")
        h.host.hooks = [HookRegistration(point, "guard", broken, timeout_seconds=0.01)]
        item = QueuedInput({"text": "input"})
        if point == "on_input":
            with pytest.raises(ConflictError) as error:
                await h.sessions.enqueue(sid, item)
            reason = str(error.value)
            assert not h.store.query.list_queued_inputs(sid)
        else:
            if point == "on_turn_complete":
                provider.rounds = [reply("candidate")]
            await h.sessions.enqueue(sid, item)
            run = await h.engine.serve_one()
            if point == "on_turn_complete":
                assert run.termination_reason == "failed"
                reason = run.error
            else:
                assert run.status == "completed"
                reason = str(provider.requests[1].frames[-1].messages[-1].content)
        assert not h.runtime.invocations and "guard" in reason and "sample-private" not in reason
        assert {"timeout": "TimeoutError", "exception": "token=***", "invalid": "decision"}[
            failure
        ] in reason


async def test_each_tool_hook_receives_its_own_arguments_and_deny_wins(home):
    seen = []

    def handler(action):
        async def decide(session, payload):
            seen.append(dict(payload["arguments"]))
            payload["arguments"]["extra"] = True
            return {"permission": action}

        return decide

    with home(Script([tool_call("Act"), ProviderStreamEvent("done")], reply())) as h:
        sid = h.create()
        h.host.tools["Act"] = ToolDefinition("Act", "Act")
        h.host.hooks = [
            HookRegistration("before_tool_call", "review", handler("ask"), 1),
            HookRegistration("before_tool_call", "plan", handler("deny"), 2),
        ]
        await h.sessions.enqueue(sid, QueuedInput({"text": "input"}))
        assert (await h.engine.serve_one()).status == "completed"
        assert seen == [{}, {}] and not h.runtime.invocations
        messages = h.store.query.list_messages(sid).messages
        assert "permission denied" in str(
            next(m.content for m in messages if m.role == "tool_result")
        )


async def test_turn_feedback_reaches_the_next_request_in_priority_order(home):
    def policy(feedback):
        async def decide(session, payload):
            return (
                {"allow_finish": False, "feedback": feedback}
                if payload["text"] == "draft"
                else None
            )

        return decide

    with home(Script(reply("draft"), reply("final"))) as h:
        sid = h.create()
        h.host.hooks = [
            HookRegistration("on_turn_complete", "second", policy("Add sources."), 20),
            HookRegistration("on_turn_complete", "first", policy("Check totals."), 10),
        ]
        await h.sessions.enqueue(sid, QueuedInput({"text": "input"}))
        assert (await h.engine.serve_one()).status == "completed"
        correction = "Check totals.\n\nAdd sources."
        assert [
            m.content for m in h.store.query.list_messages(sid).messages if m.role == "harness"
        ] == [correction]
        assert any(
            message.content == correction
            for frame in h.host.provider.requests[1].frames
            for message in frame.messages
        )


async def test_hook_snapshot_freezes_membership_and_filters_inactive_modes(home):
    async def allow(session, payload):
        return {"allow": True}

    with home(Script()) as h:
        sid = h.create()
        hooks = [
            HookRegistration("on_input", "review", allow),
            HookRegistration("on_input", "plan", allow, when_mode="plan"),
        ]
        h.host.hooks = hooks
        with closing(h.host.snapshot()) as snapshot:
            h.host.hooks = []
            results = [
                hook.owner_id
                async for hook, _ in HookRunner().decisions(
                    snapshot, "on_input", h.sessions.get(sid), {}
                )
            ]
            assert results == ["review"]
