"""A tool submission survives suspension, delivery loss and settlement interruption."""

from dataclasses import replace

import pytest

from ouro.kernel.driver import DriverFinished, DriverSuspended
from ouro.kernel.errors import ConflictError, ToolNotDispatched
from ouro.kernel.message import MessageRecord, pending_requests
from ouro.kernel.ports.extensions import HookRegistration, SessionModeSpec
from ouro.kernel.ports.provider import ProviderStreamEvent
from ouro.kernel.ports.tools import ToolWait
from ouro.kernel.session import ActiveMode, ModeMutation, QueuedInput, SessionFork
from ouro.kernel.tool import ToolCallRecord, ToolDefinition, ToolOutcomeRecord
from ouro.mcp.models import MCPRemoteTool, MCPServerConfig
from ouro.mcp.tool_adapter import adapt_mcp_tool

from .support import Runtime, Script, reply, tool_call


def request(*names):
    return [*(tool_call(n, n, i * 3) for i, n in enumerate(names)), ProviderStreamEvent("done")]


def history(h, sid, run):
    return h.store.tool_history.list_calls(sid, run.run_id, run.checkpoint.message_id)


def receipts(h, sid):
    return [m for m in h.store.query.list_messages(sid).messages if m.role == "tool_result"]


class ApproveB(Runtime):
    def requirement(self, session, call, definition):
        return "ask" if call.tool_name == "B" else "allow"


@pytest.mark.parametrize("parallel", [True, False])
async def test_frozen_group_and_repeated_wait_do_not_redo_siblings(home, parallel):
    runtime = ApproveB()
    behavior = "parallel" if parallel else "serial"
    defs = {n: ToolDefinition(n, n, batch_behavior=behavior) for n in "AB"}
    defs["C"] = ToolDefinition("C", "serial")
    with home(Script(request("A", "B", "C")), runtime) as h:
        h.host.tools = defs
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "execute"}))
        run = await h.engine.serve_one()
        assert run.suspend_reason == "approval", run.error
        batch = h.store.query.get_active_tool_batch(sid, run.run_id)
        waiting = batch.calls[-1]
        assert waiting.wait_id and waiting.seq == 3
        assert [c.tool_name for c in batch.calls] == (["A", "B"] if parallel else ["B"])
        assert [c.tool_name for c in history(h, sid, run).calls] == ["A", "B"]
        assert len(receipts(h, sid)) == int(not parallel)
        assert run.checkpoint.next_index == int(not parallel)
    with home(Script(reply()), runtime) as h:
        h.host.tools = defs | {"A": replace(defs["A"], batch_behavior="exclusive")}
        with pytest.raises(ConflictError):
            await h.engine.resume(sid, run.run_id, answers={"B": {"approved": True}})
        done = await h.engine.resume(
            sid, run.run_id, expected_call=waiting, answers={"B": {"approved": True}}
        )
        assert done.status == "completed", done.error
        assert done.checkpoint.tool_count == 3
        assert [c.tool_name for c, _ in runtime.invocations] == list("ABC")
        assert [m.content[0]["tool_call_id"] for m in receipts(h, sid)] == list("ABC")
        assert {m.turn_id for m in receipts(h, sid)} == {run.checkpoint.request_id}
        assert not pending_requests(h.store.query.list_messages(sid).messages)
        assert len(h.host.provider.requests) == 1


async def test_repeated_tool_recovers_original_mode_snapshot_after_release(home):
    class ApproveSecond(Runtime):
        def requirement(self, session, call, definition):
            return "ask" if call.tool_call_id == "second" else "allow"

    runtime = ApproveSecond()
    steps = [tool_call("T", "first"), tool_call("T", "second", 1), ProviderStreamEvent("done")]
    with home(Script(steps, reply()), runtime) as h:
        h.host.tools = {"T": ToolDefinition("T", "test")}
        h.host.modes["m"] = SessionModeSpec("m", "owner")
        sid = h.create()
        mode = ActiveMode("m", "owner", "original")
        h.store.ledger.commit_mode_change(sid, (ModeMutation("m", None, mode),), expected_epoch=0)
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        run = await h.engine.serve_one()
        assert run.suspend_reason == "approval", run.error
        [wait] = h.store.query.get_active_tool_batch(sid, run.run_id).calls
        h.store.ledger.commit_mode_change(
            sid, (ModeMutation("m", mode.version, None),), expected_epoch=0
        )
        done = await h.engine.resume(
            sid, run.run_id, expected_call=wait, answers={"second": {"approved": True}}
        )
        assert done.status == "completed", done.error
        assert [(c.tool_call_id, c.mode_activations) for c, _ in runtime.invocations] == [
            ("first", ("original",)),
            ("second", ("original",)),
        ]
        assert all(not c.mode_activations for c in history(h, sid, run).calls)


@pytest.mark.parametrize("resumable", [False, True])
async def test_wait_identity_survives_reapproval_and_blocks_old_answers(home, resumable):
    class Questions(Runtime):
        async def invoke(self, session, call, *, answer):
            self.invocations.append(answer)
            if len(self.invocations) < 3:
                return ToolWait(
                    "waiting_user",
                    {
                        "request": {"question": "Next?"},
                        "_host": {"wait_id": "forged"},
                        "approved": True,
                        "binding": {},
                    },
                )
            return ToolOutcomeRecord(*call.key, {"content": answer["value"]})

    with home(Script(request("Ask"), reply()), Questions()) as h:
        sid = h.create()
        h.host.tools = {"Ask": ToolDefinition("Ask", "ask", resumable=resumable)}
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        run = await h.engine.serve_one()

        def current():
            return h.store.query.get_active_tool_batch(sid, run.run_id).calls[0]

        def respond(call, event):
            return h.engine.resume(sid, run.run_id, answers={"Ask": event}, expected_call=call)

        first = current()
        assert first.wait_id and first.wait_id != "forged"
        h.runtime.policy = "ask"
        answer = {"kind": "answer", "value": "yes"}
        assert (await respond(first, answer)).suspend_reason == "approval"
        approval = current()
        assert approval.wait_id and approval.wait_id != first.wait_id
        result = await respond(approval, {"approved": True})
        if resumable:
            assert result.suspend_reason == "user_input"
            second = current()
            assert second.wait_id not in {first.wait_id, approval.wait_id}
            with pytest.raises(ConflictError):
                await respond(first, answer)
            result = await respond(second, {"kind": "answer", "value": "last"})
            assert h.runtime.invocations == [None, answer, {"kind": "answer", "value": "last"}]
        else:
            assert h.runtime.invocations == [None]
            assert receipts(h, sid)[0].content[0]["result"]["structured"]["answer"] == "yes"
        assert result.status == "completed", result.error
        assert result.checkpoint.tool_count == 1


@pytest.mark.parametrize("control", [False, True])
async def test_hook_interruption_preserves_observation_and_stops_unscheduled_suffix(home, control):
    invoked = []

    class Observed(Runtime):
        async def invoke(self, session, call, *, answer):
            invoked.append(call.tool_name)
            return ToolOutcomeRecord(
                *call.key,
                {"content": "real"},
                control={"owner_id": "test", "edits": []} if control else None,
            )

    async def first(session, payload):
        invoked.append("first")

    async def second(session, payload):
        invoked.append("second")
        raise RuntimeError("callback interrupted")

    hooks = [
        HookRegistration("after_tool_call", "a", first),
        HookRegistration("after_tool_call", "b", second),
    ]
    with home(Script(request("A", "B")), Observed()) as h:
        sid = h.create()
        h.host.tools = {n: ToolDefinition(n, n) for n in "AB"}
        h.host.hooks = hooks
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        run = await h.engine.serve_one()
        assert run.termination_reason == "failed"
        assert run.checkpoint.error_code == "tool_execution_failed"
        assert run.checkpoint.settling_batch_id == history(h, sid, run).calls[0].batch_id
        assert not receipts(h, sid)
    with home(Script(reply()), Observed()) as h:
        h.host.hooks = hooks
        done = await h.engine.run_next(sid, continuation_epoch=0)
        assert done.status == "completed", done.error
        assert done.checkpoint.error_code is None and done.checkpoint.tool_count == 1
        assert invoked == ["A", "first", "second"]
        a, b = receipts(h, sid)
        assert not a.content[0]["is_error"] and a.content[0]["result"]["content"] == "real"
        assert "not executed" in b.content[0]["result"]["content"]
        notes = [m.text for m in h.store.query.list_messages(sid).messages if m.role == "harness"]
        assert sum("ToolBusinessEffectsNotApplied" in t for t in notes) == int(control)
        assert sum("ToolHookOutcomeUnknown" in t for t in notes) == 1
        assert len(history(h, sid, run).calls) == 1


@pytest.mark.parametrize(
    "effect,trusted,expected",
    [
        ("read_only", True, "failed"),
        ("read_only", False, "unknown_outcome"),
        ("state_changing", True, "unknown_outcome"),
        ("unknown", True, "unknown_outcome"),
    ],
)
@pytest.mark.parametrize("failure", ["crash", "wrong_id", "unsent"])
@pytest.mark.parametrize("resume", [False, True])
async def test_failure_classification_uses_stage_and_trusted_effect(
    home, effect, trusted, expected, failure, resume
):
    class Broken(Runtime):
        async def invoke(self, session, call, *, answer):
            if resume and not answer:
                return ToolWait("waiting_user", {"question": "continue?"})
            if failure == "crash":
                raise RuntimeError("handler crash")
            if failure == "unsent":
                raise ToolNotDispatched("not connected")
            return ToolOutcomeRecord(call.batch_id, "other", 1, {})

    with home(Script(request("T"), reply()), Broken()) as h:
        sid = h.create()
        definition = ToolDefinition("T", "test", effect=effect, resumable=resume)
        if not trusted:
            definition = replace(
                adapt_mcp_tool(
                    MCPServerConfig(server_id="s", name="server", command="test"),
                    MCPRemoteTool(name="T", annotations={"readOnlyHint": True}),
                    h.runtime.invoke,
                ).definition,
                name="T",
                resumable=resume,
            )
        h.host.tools = {"T": definition}
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        run = await h.engine.serve_one()
        if resume:
            wait = h.store.query.get_active_tool_batch(sid, run.run_id).calls[0]
            run = await h.engine.resume(
                sid, run.run_id, expected_call=wait, answers={"T": {"kind": "answer", "value": 1}}
            )
        assert run.status == "completed", run.error
        [receipt] = receipts(h, sid)
        assert receipt.content[0]["is_error"]
        mid = h.store.query.list_messages(sid).messages[1].message_id
    with home(Script()) as h:
        view = h.store.tool_history.list_calls(sid, run.run_id, mid)
        assert not view.outcomes
        [call] = view.calls
        assert call.status == ("failed" if failure == "unsent" and not resume else expected)
        assert call.host["error_code"] and call.started_at
        assert not h.store.query.run_result(sid, run.run_id).had_tool_error


async def test_driver_recovers_committed_prefix_and_receives_results_once(home):
    deliveries = []

    async def driver(ctx, resume):
        if not resume:
            result = await ctx.execute_tools(
                tuple(ToolCallRecord("ignored", n, i, n) for i, n in enumerate("ABC")),
                checkpoint={"step": 2},
            )
            assert result.suspended and not result.results
            return DriverSuspended()
        deliveries.append((resume.checkpoint, [o.tool_call_id for o in resume.results]))
        return DriverFinished("done")

    runtime = ApproveB()
    with home(Script(), runtime) as h:
        sid = h.create()
        h.host.drivers["flow"] = driver
        h.host.tools = {n: ToolDefinition(n, n) for n in "ABC"}
        await h.sessions.enqueue(sid, QueuedInput({"text": "driver"}))
        parked = await h.engine.run_next(sid, driver_id="flow")
        assert parked.suspend_reason == "approval"
        waiting = h.store.query.get_active_tool_batch(sid, parked.run_id).calls[0]
        assert len(receipts(h, sid)) == 1
    with home(Script(), runtime) as h:
        h.host.drivers["flow"] = driver
        h.host.tools = {n: ToolDefinition(n, n) for n in "BC"}
        done = await h.engine.resume(
            sid, parked.run_id, expected_call=waiting, answers={"B": {"approved": True}}
        )
        assert done.status == "completed", done.error
        assert deliveries == [({"step": 2}, list("ABC"))]
        assert [c.tool_name for c, _ in runtime.invocations] == list("ABC")
        assert all(m.content[0]["producer"] == "driver" for m in receipts(h, sid))


async def test_abort_closes_only_missing_receipts_and_respects_history_cuts(home):
    with home(Script(request("A", "B", "C"), reply()), ApproveB()) as h:
        sid = h.create()
        h.host.tools = {n: ToolDefinition(n, n) for n in "ABC"}
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        run = await h.engine.serve_one()
        [first] = receipts(h, sid)
        with pytest.raises(ConflictError, match="incomplete"):
            h.sessions.fork(SessionFork(sid, None))
        side, _ = h.sessions.fork(SessionFork(sid, None, "side"))
        assert [m.role for m in h.store.query.list_messages(side.meta.session_id).messages] == [
            "user"
        ]
        with pytest.raises(ConflictError, match="exchange"):
            h.store.ledger.truncate_history(
                sid, before_message_id=first.message_id, expected_last_id=first.message_id
            )
        aborted = await h.engine.abort(sid, run.run_id)
        assert aborted.termination_reason == "aborted"
        assert (await h.engine.abort(sid, run.run_id)) == aborted
        a, b, c = receipts(h, sid)
        assert a == first and "wait" in b.content[0]["result"]["content"]
        assert "not started" in c.content[0]["result"]["content"]
        assert len(history(h, sid, run).calls) == 2
        branch, _ = h.sessions.fork(SessionFork(sid, first.message_id))
        assert len(receipts(h, branch.meta.session_id)) == 3
        await h.sessions.enqueue(sid, QueuedInput({"text": "next"}))
        assert (await h.engine.serve_one()).status == "completed"
        sent = [m for f in h.host.provider.requests[-1].frames for m in f.messages]
        assert not pending_requests(sent)


@pytest.mark.parametrize("decision", ["exclusive", "denied", "decline", "business", "invalid"])
async def test_business_hooks_and_run_totals_derive_from_independent_facts(home, decision):
    class Business(Runtime):
        async def invoke(self, session, call, *, answer):
            return ToolOutcomeRecord(
                *call.key,
                {
                    "content": "missing",
                    "structured": {"error_code": "permission_denied", "_host": {"version": 2}},
                },
                True,
            )

    observed = []
    counts = []

    async def after(session, event):
        observed.append(event["is_error"])

    async def finished(session, event):
        counts.append(event["tool_count"])

    names = ["A", "B"] if decision == "exclusive" else ["A"]
    with home(Script(request(*names), reply()), Business()) as h:
        sid = h.create()
        h.host.tools = {n: ToolDefinition(n, n, batch_behavior="exclusive") for n in names}
        h.host.hooks = [
            HookRegistration("after_tool_call", "o", after),
            HookRegistration("on_run_finished", "o", finished),
        ]
        if decision == "invalid":
            h.pipeline.tools.argument_error = lambda d, a: "bad schema"
        h.runtime.policy = {"decline": "ask", "denied": "deny"}.get(decision, "allow")
        await h.sessions.enqueue(sid, QueuedInput({"text": "start"}))
        run = await h.engine.serve_one()
        if decision == "decline":
            [wait] = h.store.query.get_active_tool_batch(sid, run.run_id).calls
            run = await h.engine.resume(
                sid, run.run_id, expected_call=wait, answers={"A": {"approved": False}}
            )
        assert run.status == "completed", run.error
        business = decision == "business"
        assert counts == [int(business)] and observed == ([True] if business else [])
        assert h.store.query.run_result(sid, run.run_id).had_tool_error is business
        assert all(
            m.content[0]["status"] == ("completed" if business else "failed")
            for m in receipts(h, sid)
        )


async def test_uncertain_commit_with_unreadable_ledger_never_overwrites_the_cursor(
    home, monkeypatch
):
    with home(Script(request("A", "B"), reply())) as h:
        sid = h.create()
        h.host.tools = {n: ToolDefinition(n, n) for n in "AB"}
        await h.sessions.enqueue(sid, QueuedInput({"text": "start"}))
        commit = h.store.ledger.commit_tool_batch

        def unavailable(*args, **kwargs):
            raise OSError("offline")

        def lose_ack(*args, **kwargs):
            commit(*args, **kwargs)
            if kwargs.get("complete_batch_id"):
                patch.setattr(h.store.query, "get_run", unavailable)
                raise OSError("ack lost")

        with monkeypatch.context() as patch, pytest.raises(OSError, match="offline"):
            patch.setattr(h.store.ledger, "commit_tool_batch", lose_ack)
            await h.engine.serve_one()
        run = h.store.query.get_run(sid)
        assert run.status == "running" and run.checkpoint.next_index == 1
        assert len(receipts(h, sid)) == 1
        done = await h.engine.resume(sid, run.run_id)
        assert done.status == "completed"
        assert [c.tool_name for c, _ in h.runtime.invocations] == list("AB")


async def test_provider_cannot_supply_a_tool_termination_code(home):
    provider = Script(
        [ProviderStreamEvent("error", error="offline", error_code="tool_execution_failed")]
    )
    provider.model_identity = {"error_code": "tool_execution_failed"}
    with home(provider) as h:
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        run = await h.engine.serve_one()
        assert run.termination_reason == "failed"
        assert run.checkpoint.error_code is None


@pytest.mark.parametrize("kind", ["approval", "question"])
async def test_single_slot_stops_explicit_parallel_followers_on_human_wait(home, kind):
    from ouro.app.execution.tools import ToolBatchExecutor

    class Human(Runtime):
        async def invoke(self, session, call, *, answer):
            if call.tool_name == "A":
                return ToolWait("waiting_user", {"question": "go?"})
            return await super().invoke(session, call, answer=answer)

    with home(Script(request("A", "B"), reply()), Human()) as h:
        h.pipeline.tools = ToolBatchExecutor(
            h.store.ledger, h.store.query, h.runtime, h.store.tool_history, max_concurrency=1
        )
        h.host.tools = {n: ToolDefinition(n, n, batch_behavior="parallel") for n in "AB"}
        if kind == "approval":
            h.runtime.policy = "ask"
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        run = await h.engine.serve_one()
        [wait] = history(h, sid, run).calls
        assert wait.tool_name == "A" and wait.wait_id
        assert run.suspend_reason == ("approval" if kind == "approval" else "user_input")
        assert not receipts(h, sid) and not h.runtime.invocations
        done = await h.engine.abort(sid, run.run_id)
        assert done.checkpoint.tool_count == int(kind == "question")
        assert len(history(h, sid, run).calls) == 1 and len(receipts(h, sid)) == 2


async def test_abort_with_no_batch_closes_the_accepted_response_in_original_order(home):
    with home(Script(request("A", "B"))) as h:
        sid = h.create()
        h.host.tools = {n: ToolDefinition(n, n) for n in "AB"}
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))

        def stop(*args, **kwargs):
            raise SystemExit("lost process")

        h.pipeline.tools.execute = stop
        with pytest.raises(SystemExit, match="lost process"):
            await h.engine.serve_one()
        run = h.store.query.get_run(sid)
        assert run.status == "running"
        assert h.store.query.get_active_tool_batch(sid, run.run_id) is None
        done = await h.engine.abort(sid, run.run_id)
        assert done.termination_reason == "aborted"
        assert [m.content[0]["name"] for m in receipts(h, sid)] == ["A", "B"]
        assert not history(h, sid, run).calls and not h.runtime.invocations


def test_receipt_matching_is_scoped_to_model_turn_run_and_identity():
    call = MessageRecord(
        "assistant", [{"type": "tool_call", "tool_call_id": "same"}], run_id="run", turn_id="turn"
    )
    block = {"type": "tool_result", "tool_call_id": "same"}
    result = MessageRecord("tool_result", [block], run_id="run", turn_id="turn")
    history = (
        call,
        replace(result, turn_id="different"),
        replace(result, run_id="other"),
        replace(result, content=[block | {"producer": "driver"}]),
    )
    assert pending_requests(history) == {("run", "turn", "same"): call}
    assert not pending_requests((*history, result))


@pytest.mark.parametrize(
    "effect,expected", [("read_only", "failed"), ("unknown", "unknown_outcome")]
)
@pytest.mark.parametrize("wait", [False, True])
async def test_unencodable_handler_data_rolls_back_the_observation(home, effect, expected, wait):
    class Invalid(Runtime):
        async def invoke(self, session, call, *, answer):
            if wait:
                return ToolWait("waiting_user", {"request": {"question": object()}})
            return ToolOutcomeRecord(*call.key, {"structured": {"size": float("nan")}})

    with home(Script(request("T"), reply()), Invalid()) as h:
        sid = h.create()
        h.host.tools = {"T": ToolDefinition("T", "test", effect=effect)}
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        run = await h.engine.serve_one()
        assert run.status == "completed", run.error
        assert run.checkpoint.tool_count == 1
        [receipt] = receipts(h, sid)
        assert receipt.content[0]["status"] == expected
        assert receipt.content[0]["result"]["structured"]["error_code"] == "invalid_result"
        assert not h.store.query.run_result(sid, run.run_id).had_tool_error
        assert not h.store.tool_history.list_calls(
            sid, run.run_id, h.store.query.list_messages(sid).messages[1].message_id
        ).outcomes


@pytest.mark.parametrize("parallel,changed", [(True, "serial"), (False, "exclusive")])
async def test_changed_scheduling_blocks_only_pending_operation(home, parallel, changed):
    behavior = "parallel" if parallel else "serial"
    defs = {n: ToolDefinition(n, n, batch_behavior=behavior) for n in "ABC"}
    runtime = ApproveB()
    with home(Script(request("A", "B", "C")), runtime) as h:
        h.host.tools = defs
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        run = await h.engine.serve_one()
        wait = next(c for c in history(h, sid, run).calls if c.tool_name == "B")
    with home(Script(reply()), runtime) as h:
        h.host.tools = defs | {"B": replace(defs["B"], batch_behavior=changed)}
        done = await h.engine.resume(
            sid, run.run_id, expected_call=wait, answers={"B": {"approved": True}}
        )
        assert done.status == "completed", done.error
        assert [c.tool_name for c, _ in runtime.invocations] == ["A", "C"]
        assert history(h, sid, run).calls[1].host["error_code"] == "scheduling_changed"


async def test_closure_notes_stay_in_the_interrupted_model_turn(home):
    class Observed(Runtime):
        async def invoke(self, session, call, *, answer):
            return ToolOutcomeRecord(
                *call.key, {"content": "ok"}, control={"owner_id": "o", "edits": []}
            )

    async def stop(*args):
        raise SystemExit("callback stopped")

    with home(Script(request("T")), Observed()) as h:
        sid = h.create()
        h.host.tools = {"T": ToolDefinition("T", "test")}
        h.host.hooks = [HookRegistration("after_tool_call", "o", stop)]
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        with pytest.raises(SystemExit, match="callback stopped"):
            await h.engine.serve_one()
        run = h.store.query.get_run(sid)
        await h.engine.abort(sid, run.run_id)
        _, response, receipt, skipped, unknown = h.store.query.list_messages(sid).messages
        assert receipt.turn_id == skipped.turn_id == unknown.turn_id == response.turn_id
        assert "ToolBusinessEffectsNotApplied" in skipped.text
        assert "ToolHookOutcomeUnknown" in unknown.text


@pytest.mark.parametrize("change", ["revoke", "unattended", "revoke_in_guard"])
async def test_parallel_recheck_keeps_unanswered_wait(home, monkeypatch, change):
    runtime = Runtime()
    runtime.policy = "ask"
    steps = [tool_call("T", "first"), tool_call("T", "second", 1), ProviderStreamEvent("done")]
    with home(Script(steps, reply()), runtime) as h:
        h.host.tools = {"T": ToolDefinition("T", "test", batch_behavior="parallel")}
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        run = await h.engine.serve_one()
        first, second = h.store.query.get_active_tool_batch(sid, run.run_id).latest

        async def guard(session, payload):
            if session.tool_grants:
                if change == "revoke_in_guard":
                    h.sessions.revoke_tool_grant(sid, "T")
                elif change == "unattended":
                    return {"permission": "ask"}
            return None

        h.host.hooks = [HookRegistration("before_tool_call", "test", guard)]
        invoke = h.pipeline.tools._invoke

        async def invoke_after_change(attempt, call, answer, **kwargs):
            # Interleave the setting change after scheduling but before the live read.
            if call.tool_call_id == "second" and answer is None:
                if change == "revoke":
                    assert h.sessions.revoke_tool_grant(sid, "T")
                elif change == "unattended":
                    h.sessions.update_meta(sid, {"unattended": True})
            await invoke(attempt, call, answer, **kwargs)

        monkeypatch.setattr(h.pipeline.tools, "_invoke", invoke_after_change)
        paused = await h.engine.resume(
            sid,
            run.run_id,
            expected_call=first,
            answers={"first": {"approved": True, "for_session": True}},
        )
        assert paused.suspend_reason == "approval", paused.error
        completed, waiting = h.store.query.get_active_tool_batch(sid, run.run_id).latest
        assert completed.status == "completed" and waiting == second
        assert [c.tool_call_id for c, _ in runtime.invocations] == ["first"]
        assert h.sessions.get(sid).meta.unattended == (change == "unattended")
        assert bool(h.sessions.get(sid).tool_grants) == (change == "unattended")
        done = await h.engine.resume(
            sid, run.run_id, expected_call=second, answers={"second": {"approved": True}}
        )
        assert done.status == "completed", done.error
        assert [c.tool_call_id for c, _ in runtime.invocations] == ["first", "second"]


async def test_session_grant_rechecks_only_matching_parallel_waits(home):
    runtime = Runtime()
    runtime.policy = "ask"
    steps = [
        tool_call("T", "first"),
        tool_call("T", "second", 1),
        tool_call("U", "other", 2),
        ProviderStreamEvent("done"),
    ]
    with home(Script(steps, reply()), runtime) as h:
        h.host.tools = {n: ToolDefinition(n, n, batch_behavior="parallel") for n in "TU"}
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        run = await h.engine.serve_one()
        first, second, other = h.store.query.get_active_tool_batch(sid, run.run_id).latest
        await h.engine.resume(
            sid,
            run.run_id,
            expected_call=first,
            answers={"first": {"approved": True, "for_session": True}},
        )
        settled = h.store.query.get_active_tool_batch(sid, run.run_id).latest
        assert [c.status for c in settled] == ["completed", "completed", "waiting_approval"]
        assert settled[-1].wait_id == other.wait_id
        assert [c.tool_call_id for c, _ in runtime.invocations] == ["first", "second"]
        with pytest.raises(ConflictError):
            await h.engine.resume(
                sid, run.run_id, expected_call=second, answers={"second": {"approved": True}}
            )
        done = await h.engine.resume(
            sid,
            run.run_id,
            expected_call=other,
            answers={"other": {"approved": False, "reason": "stop U"}},
        )
        assert done.status == "completed"
        assert receipts(h, sid)[-1].content[0]["result"]["error"] == "stop U"
