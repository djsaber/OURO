"""Real tool execution and cold SQLite recovery with only the interpreter substituted."""

import asyncio
import json
from dataclasses import replace
from datetime import datetime

import pytest

from ouro.app.execution.programmatic import Programs
from ouro.kernel.errors import ConflictError
from ouro.kernel.message import MessageRecord
from ouro.kernel.ports.extensions import HookRegistration, SessionModeSpec
from ouro.kernel.ports.tools import ProgramCompleted, ToolRequest, ToolWait
from ouro.kernel.program import program_checkpoint
from ouro.kernel.run import RunRecord
from ouro.kernel.submission import Submission, model_calls
from ouro.kernel.tool import ToolDefinition, ToolOutcomeRecord
from ouro.tools.builtin import builtin_run_code_definition
from tests.app.support import Runtime, Script, reply


class Program:
    def __init__(self, *events):
        self.events = events
        self.starts = self.closes = 0
        self.inputs = []

    async def start(self, code, submitted_at, replay_steps):
        assert code == "fixed program"
        self.starts += 1
        self.inputs = []
        return self.events[0]

    async def resume(self, result):
        self.inputs.append(result)
        return self.events[len(self.inputs)]

    async def aclose(self):
        self.closes += 1


DONE = ProgramCompleted({"value": {"done": True}})
RUN_CODE = builtin_run_code_definition()
READ = ToolRequest("Read", {})
WRITE = ToolRequest("Write", {"path": "a"})
TOOLS = {
    "Read": ToolDefinition("Read", "read", effect="read_only"),
    "Write": ToolDefinition("Write", "write", effect="state_changing", resumable=True),
}


def configure(h, program, tools=None):
    h.pipeline.programs = Programs(lambda: program)
    h.host.tools = dict(TOOLS if tools is None else tools)
    h.host.modes["mode"] = SessionModeSpec("mode", "test")


def admit(h, program, tools=None):
    """Stand in for the private admission of one completed model response."""
    configure(h, program, tools)
    return seed(h.store.ledger, h.create(), h.host.tools)


def seed(ledger, sid, tools, activations=(), native=None):
    run = ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
    block = {
        "type": "tool_call",
        "name": native.name if native else RUN_CODE.name,
        "tool_call_id": "p",
        "arguments": native.arguments if native else {"code": "fixed program"},
    }
    message = MessageRecord("assistant", [block], turn_id="turn")
    plan = Submission.admit(
        model_calls(message),
        tools if native else {RUN_CODE.name: RUN_CODE},
        1,
        message=message,
    )
    block["batch_id"] = plan.calls[0].batch_id
    facts = (plan.checkpoint() if native else program_checkpoint(plan, tools, activations)) | {
        "message_id": message.message_id,
        "phase": "model_tools",
        "mode_activations": list(activations),
        "tool_count": 0,
    }
    ledger.commit_turn_step(sid, replace(run, checkpoint=facts), messages=(message,))
    return sid, run.run_id


def receipt(h, ids):
    sid, rid = ids
    messages = h.store.query.list_messages(sid).messages
    response = next(m for m in messages if m.role == "assistant")
    [message] = [m for m in messages if m.role == "tool_result"]
    [block] = message.content
    assert block["tool_call_id"] == "p" and message.turn_id == "turn"
    history = h.store.tool_history.list_calls(sid, rid, response.message_id)
    [parent] = [c for c in history.latest if c.host.get("program_parent")]
    assert parent.status == block["status"]
    if parent.started_at is not None:
        assert datetime.fromisoformat(block["started_at"]) == parent.started_at
        ended_at = datetime.fromisoformat(block["result"]["ended_at"])
        assert parent.started_at <= ended_at <= message.created_at
    else:
        assert block["started_at"] is None and "ended_at" not in block["result"]
    assert bool([o for o in history.outcomes if o.key == parent.key]) == (
        parent.status == "completed"
    )
    assert h.store.query.get_active_tool_batch(*ids) is None
    return block, history


async def answer(h, ids, call, **event):
    return await h.engine.resume(*ids, expected_call=call, answers={call.tool_call_id: event})


def current(h, ids):
    [call] = h.store.query.get_active_tool_batch(*ids).calls
    return call


@pytest.mark.parametrize("steps", [0, 1, 2])
async def test_program_is_timed_but_only_dispatched_steps_count(home, steps):
    program = Program(*([READ] * steps), DONE)
    with home(Script(reply())) as h:
        ids = admit(h, program)
        end = await h.engine.resume(*ids)
        assert end.status == "completed", end.error
        assert end.checkpoint["tool_count"] == steps
        block, history = receipt(h, ids)
        assert block["started_at"] and block["result"]["ended_at"]
        assert not block["is_error"] and json.loads(block["result"]["content"]) == {"done": True}
        assert len({c.batch_id for c in history.calls}) == steps + 1
        assert history.started_count == steps
        assert program.closes == 1 and len(program.inputs) == steps
        assert len(h.host.provider.requests) == 1
        assert "parent_call_id" not in str(h.host.provider.requests)


class Multi(Runtime):
    def permission(self, session, call, definition):
        return "approval" if call.tool_name == "Write" else "auto"

    async def invoke(self, session, call, *, answer):
        self.invocations.append((call, answer))
        if call.tool_name == "Read":
            return ToolOutcomeRecord(*call.key, {"content": "read", "structured": {"ok": 1}}, True)
        if answer is None or answer["value"] == "first":
            return ToolWait(
                "waiting_user", {"question": "one" if not answer else "two", "_host": {"step": 999}}
            )
        assert call.arguments == {"path": "b"}
        return ToolOutcomeRecord(
            *call.key,
            {"content": "saved"},
            control={"owner_id": "test", "edits": [{"mode_id": "mode", "state": {"v": 1}}]},
        )


async def test_rebuild_uses_original_request_and_resumes_the_edited_attempt_once(home):
    runtime = Multi()
    program = Program(READ, WRITE, READ, DONE)
    hooks = []
    pending = None

    async def observe(session, data):
        hooks.append(data["name"])

    for index, event in enumerate(
        (
            None,
            {"approved": True, "arguments": {"path": "b"}},
            {"kind": "answer", "value": "first"},
            {"kind": "answer", "value": "second"},
        )
    ):
        with home(Script(reply()), runtime) as h:
            configure(h, program)
            h.host.hooks = [HookRegistration("after_tool_call", "test", observe)]
            if index == 0:
                ids = admit(h, program)
                run = await h.engine.resume(*ids)
                program_start = run.checkpoint["program"]["started_at"]
            else:
                run = await answer(h, ids, pending, **event)
            if index < 3:
                assert run.status == "suspended", run.error
                assert run.checkpoint["program"]["settled_step"] == 1
                assert run.checkpoint["tool_count"] == 1
                assert not [
                    m
                    for m in h.store.query.list_messages(ids[0]).messages
                    if m.role == "tool_result"
                ]
                waiting = current(h, ids)
                assert waiting.host["step"] == 2
                if index:
                    assert waiting.key == pending.key and waiting.wait_id != pending.wait_id
                    assert waiting.host["original_arguments"] == WRITE.arguments
                    with pytest.raises(ConflictError):
                        await answer(h, ids, pending, **event)
                pending = waiting
            else:
                assert run.status == "completed", run.error
                assert run.checkpoint["tool_count"] == 3
                parent, _ = receipt(h, ids)
                assert not parent["is_error"]
                assert parent["started_at"] == program_start
                assert h.store.query.run_result(*ids).had_tool_error
                [mode] = h.store.query.get_session(ids[0]).modes.modes
                assert runtime.invocations[-1][0].interaction["mode_activations"] == [
                    mode.activation_id
                ]
            assert program.inputs[0] == {
                "is_error": True,
                "structured": {"ok": 1},
                "content": "read",
                "resources": [],
                "output_truncated": False,
            }
    assert program.starts == program.closes == 4
    assert hooks == ["Read", "Write", "Read"]
    assert [c.arguments for c, _ in runtime.invocations] == [{}, *([{"path": "b"}] * 3), {}]


@pytest.mark.parametrize(
    "change",
    ["prefix", "current", "early", "binding", "permission", "new_tool", "declined"],
)
async def test_recovery_checks_history_before_any_authorized_side_effect(home, change):
    original = ToolRequest("Read", {"a": [1, 2], "b": True})
    program = Program(original, WRITE, DONE)
    runtime = Runtime()
    with home(Script(), runtime) as h:
        ids = admit(h, program)
        runtime.permission = lambda session, call, definition: (
            "auto" if call.tool_name == "Read" else "approval"
        )
        waiting = await h.engine.resume(*ids)
        assert waiting.status == "suspended"
        pending = current(h, ids)
    with home(Script(reply()), runtime) as h:
        configure(h, program)
        assert (await h.engine.resume(*ids)).status == "suspended"
        assert program.starts == 1
        if change == "prefix":
            program.events = (ToolRequest("Read", {"a": [1, 2], "b": 1}), WRITE, DONE)
        elif change == "current":
            program.events = (original, ToolRequest("Write", {"path": "b"}), DONE)
        elif change == "early":
            program.events = (original, DONE)
        elif change == "binding":
            h.host.tools["Write"] = replace(TOOLS["Write"], identity="replacement")
        elif change == "permission":
            runtime.permission = lambda *a: "deny"
        elif change == "new_tool":
            h.host.tools["New"] = ToolDefinition("New", "new")
            program.events = (
                ToolRequest("Read", {"b": True, "a": [1.0, 2]}),
                WRITE,
                ToolRequest("New", {}),
                DONE,
            )
        end = await answer(h, ids, pending, approved=change != "declined", arguments={"path": "b"})
        assert end.status == "completed", end.error
        block, history = receipt(h, ids)
        assert block["is_error"] and block["status"] == "failed"
        assert len(runtime.invocations) == (2 if change == "new_tool" else 1)
        assert history.started_count == len(runtime.invocations)
        if change == "declined":
            assert program.starts == 1
        assert program.closes == program.starts


@pytest.mark.parametrize(
    "fault", ["deny", "hook", "bad_argument", "not_sent", "wrong_id", "crash", "read_crash"]
)
async def test_host_failure_is_never_injected_into_program(home, fault):
    from ouro.kernel.errors import ToolNotDispatched

    class Broken(Runtime):
        async def invoke(self, session, call, *, answer):
            self.invocations.append(call)
            if fault == "not_sent":
                raise ToolNotDispatched("not sent")
            if fault == "wrong_id":
                return ToolOutcomeRecord(call.batch_id, "wrong", 1, {"content": "bad"})
            raise RuntimeError("private detail")

    async def deny(session, data):
        return {"deny": "no"}

    runtime = Broken()
    first = READ if fault == "read_crash" else WRITE
    program = Program(first, READ, DONE)
    with home(Script(reply()), runtime) as h:
        ids = admit(h, program)
        if fault == "deny":
            runtime.policy = "deny"
        elif fault == "hook":
            h.host.hooks = [HookRegistration("before_tool_call", "test", deny)]
        elif fault == "bad_argument":
            h.pipeline.tools.argument_error = lambda d, args: "invalid"
        end = await h.engine.resume(*ids)
        assert end.status == "completed", end.error
        parent, history = receipt(h, ids)
        [step] = [c for c in history.latest if c.host.get("step")]
        unknown = fault in ("wrong_id", "crash")
        assert step.status == ("unknown_outcome" if unknown else "failed")
        assert parent["is_error"] and not history.outcomes
        assert ("unknown" in parent["result"]["content"]) == unknown
        assert "private detail" not in str(parent)
        assert (
            end.checkpoint["tool_count"]
            == len(runtime.invocations)
            == int(fault not in ("deny", "hook", "bad_argument"))
        )
        assert program.inputs == [] and program.closes == 1


@pytest.mark.parametrize("at", ["before", "approval", "running", "computing", "suspended"])
async def test_cancellation_closes_only_the_parent_and_releases_scope(home, at):
    entered = asyncio.Event()

    class Wait(Runtime):
        async def invoke(self, session, call, *, answer):
            if at == "running":
                entered.set()
                await asyncio.Future()
            return ToolWait("waiting_user", {"question": "continue?"})

    class Compute(Program):
        async def start(self, code, submitted_at, replay_steps):
            self.starts += 1
            entered.set()
            await asyncio.Future()

    program = Compute() if at == "computing" else Program(WRITE, DONE)
    with home(Script(), Wait()) as h:
        ids = admit(h, program)
        if at == "approval":
            h.runtime.policy = "approval"
        if at in ("approval", "suspended"):
            assert (await h.engine.resume(*ids)).status == "suspended"
        if at in ("running", "computing"):
            task = asyncio.create_task(h.engine.resume(*ids))
            await asyncio.wait_for(entered.wait(), 5)
        if at == "computing":
            with h.sessions.observe(ids[0]) as events:
                [live] = events.current_snapshot().payload["tools"]
                assert live["name"] == "RunCode" and live["status"] == "running"
                assert live["started_at"]
        end = await h.engine.abort(*ids)
        if at in ("running", "computing"):
            with pytest.raises(asyncio.CancelledError):
                await task
        assert end.termination_reason == "aborted"
        parent, history = receipt(h, ids)
        assert parent["status"] == "aborted" and parent["is_error"] and not history.outcomes
        assert bool(parent["started_at"]) == (at != "before")
        if at == "computing":
            assert parent["started_at"] == live["started_at"]
        assert history.started_count == int(at in ("running", "suspended"))
        assert end.checkpoint["tool_count"] == history.started_count
        assert program.starts == program.closes
        assert (await h.engine.abort(*ids)) == end
        assert receipt(h, ids)[0]["result"].get("ended_at") == parent["result"].get("ended_at")


@pytest.mark.parametrize(
    "bad",
    [
        ProgramCompleted({"value": float("inf")}),
        ProgramCompleted({"value": {1: "integer key"}}),
        ProgramCompleted({"value": True, "resources": ["2/1"]}),
        ToolRequest("Read", {"bad": {1, 2}}),
        ToolRequest("RunCode", {}),
        object(),
    ],
)
async def test_untrusted_program_events_fail_closed(home, bad):
    program = Program(bad)
    with home(Script(reply())) as h:
        ids = admit(h, program)
        assert (await h.engine.resume(*ids)).status == "completed"
        parent, history = receipt(h, ids)
        assert parent["is_error"] and len(parent["result"]["content"]) <= 1024
        assert not h.runtime.invocations and not history.outcomes and program.closes == 1


async def test_large_structured_results_reach_the_program_without_entering_the_prompt(home):
    class Large(Runtime):
        async def invoke(self, session, call, *, answer):
            return ToolOutcomeRecord(
                *call.key, {"content": "ok", "structured": {"data": "x" * 300000}}
            )

    program = Program(*([READ] * 9), DONE)
    with home(Script(reply()), Large()) as h:
        ids = admit(h, program)
        end = await h.engine.resume(*ids)
        parent, history = receipt(h, ids)
        assert not parent["is_error"]
        assert history.started_count == end.checkpoint["tool_count"] == 9
        assert [len(row["structured"]["data"]) for row in program.inputs] == [300000] * 9
        assert "x" * 100 not in str(h.host.provider.requests)


@pytest.mark.parametrize("forged", [None, "res_unknown", "file:///bad", "/etc/file", "1/3", "3/1"])
async def test_media_are_owned_by_step_and_reused_in_requested_order(home, forged, tmp_path):
    class Media(Runtime):
        async def invoke(self, session, call, *, answer):
            return ToolOutcomeRecord(
                *call.key,
                {
                    "content": [
                        {"type": "text", "text": "private-"},
                        {
                            "type": "image",
                            "media_type": "image/png",
                            "uri": "data:image/png;base64,YQ==",
                        },
                        {
                            "type": "audio",
                            "media_type": "audio/wav",
                            "uri": "data:audio/wav;base64,Yg==",
                        },
                        {"type": "text", "text": "detail"},
                    ],
                    "metadata": {"output_truncated": True, "token": "secret"},
                },
            )

    selection = ["2/2", "1/1", "2/2"]
    if forged:
        selection.append(forged)
    program = Program(READ, READ, ProgramCompleted({"value": ["visible"], "resources": selection}))
    with home(Script(reply()), Media()) as h:
        ids = admit(h, program)
        end = await h.engine.resume(*ids)
        assert end.status == "completed", end.error
        parent, history = receipt(h, ids)
        for i, row in enumerate(program.inputs, 1):
            assert row["content"] == "private-detail" and row["output_truncated"]
            assert [v["ref"] for v in row["resources"]] == [f"{i}/1", f"{i}/2"]
            assert "res_" not in str(row) and "secret" not in str(row)
        assert len(list((tmp_path / "resources" / ids[0]).iterdir())) == 4
        if forged:
            assert parent["is_error"] and not parent["result"].get("resource_refs")
        else:
            outcomes = {o.key: o for o in history.outcomes}
            steps = sorted((c for c in history.calls if c.host.get("step")), key=lambda c: c.seq)
            refs = [outcomes[steps[1].key].resource_ids[1], outcomes[steps[0].key].resource_ids[0]]
            assert parent["result"]["resource_refs"] == refs
            [text, audio, image] = parent["result"]["content"]
            assert json.loads(text["text"]) == ["visible"]
            assert [a["type"] for a in (audio, image)] == ["audio", "image"]
            assert [a["resource_id"] for a in (audio, image)] == refs
            msg = next(
                m for m in h.store.query.list_messages(ids[0]).messages if m.role == "tool_result"
            )
            assert list(msg.resource_ids) == refs
            assert "private-detail" not in str(msg)


@pytest.mark.parametrize("native", [False, True])
async def test_foreign_resource_is_a_tool_contract_failure_in_both_channels(home, native):
    class InvalidResource(Runtime):
        async def invoke(self, session, call, *, answer):
            return ToolOutcomeRecord(*call.key, {"resource_refs": ["foreign"]})

    program = Program(READ, DONE)
    with home(Script(reply()), InvalidResource()) as h:
        configure(h, program)
        ids = seed(h.store.ledger, h.create(), h.host.tools, native=READ if native else None)
        result = await h.engine.resume(*ids)
        assert result.status == "completed", result.error
        messages = h.store.query.list_messages(ids[0]).messages
        [block] = [m.content[0] for m in messages if m.role == "tool_result"]
        assert block["is_error"] and block["result"]["structured"]["error_code"] == "invalid_result"
        assert not program.inputs and result.checkpoint["tool_count"] == 1
        history = h.store.tool_history.list_calls(*ids, messages[0].message_id)
        assert not history.outcomes and history.started_count == 1


@pytest.mark.parametrize("kind", ["child", "question"])
async def test_only_the_current_wait_can_continue_and_reapproval_keeps_the_answer(home, kind):
    class Ask(Runtime):
        async def invoke(self, session, call, *, answer):
            self.invocations.append(answer)
            if kind == "question":
                return ToolWait("waiting_user", {"question": "value?"})
            if answer is None:
                return ToolWait("waiting_child", {"delegation_id": "child"})
            return ToolOutcomeRecord(*call.key, {"content": "done"})

    program = Program(READ, DONE)
    runtime = Ask()
    with home(Script(reply()), runtime) as h:
        ids = admit(h, program)
        result = await h.engine.resume(*ids)
        assert result.status == "suspended", result.error
        waiting = current(h, ids)
        if kind == "child":
            with pytest.raises(ConflictError):
                await answer(h, ids, waiting, delegation_id="another")
            assert program.starts == 1
            end = await answer(h, ids, waiting, delegation_id="child")
            assert runtime.invocations == [None, {"delegation_id": "child"}]
        else:
            runtime.policy = "approval"
            value = {"chosen": "blue"}
            assert (await answer(h, ids, waiting, kind="answer", value=value)).status == "suspended"
            next_wait = current(h, ids)
            assert next_wait.status == "waiting_approval" and next_wait.wait_id != waiting.wait_id
            end = await answer(h, ids, next_wait, approved=True)
            assert runtime.invocations == [None]
            assert program.inputs[0]["structured"] == {"answer": value}
        assert end.status == "completed" and end.checkpoint["tool_count"] == 1
        assert not receipt(h, ids)[0]["is_error"]


@pytest.mark.parametrize("failure", ["start", "resume"])
async def test_interpreter_fault_closes_scope_and_does_not_leak_error_details(home, failure):
    class Broken(Program):
        async def start(self, code, submitted_at, replay_steps):
            if failure == "start":
                raise TimeoutError("private")
            return READ

        async def resume(self, result):
            raise MemoryError("private")

    program = Broken()
    with home(Script(reply())) as h:
        ids = admit(h, program)
        result = await h.engine.resume(*ids)
        assert result.status == "completed" and program.closes == 1
        block, history = receipt(h, ids)
        assert block["is_error"] and "private" not in str(block)
        assert history.started_count == int(failure == "resume")
        assert "runtime_error" in str(block)


async def test_native_truncation_precedes_exchange_and_survives_cold_replay(home):
    from ouro.tools import (
        Tool,
        ToolExecutionContext,
        ToolRegistry,
        ToolResult,
    )
    from ouro.tools import (
        ToolDefinition as NativeDefinition,
    )
    from ouro.tools.engine import EngineTools

    registry = ToolRegistry()
    reads = []

    async def handle(call, context):
        reads.append(call.tool_call_id)
        return ToolResult(
            tool_call_id=call.tool_call_id,
            tool_name="Read",
            content="x" * 1000,
            structured={"total": 1000},
        )

    registry.register(Tool(definition=NativeDefinition("Read", "read"), handler=handle))
    registry.register(Tool(definition=NativeDefinition("Write", "write"), handler=handle))
    runtime = EngineTools(
        registry,
        lambda session, d: "auto" if d.name == "Read" else "approval",
        lambda session: ToolExecutionContext(max_output_chars=80),
    )
    program = Program(READ, WRITE, DONE)
    with home(Script(), runtime) as h:
        ids = admit(h, program, runtime.definitions())
        result = await h.engine.resume(*ids)
        assert result.status == "suspended", result.error
        pending = current(h, ids)
        [value] = program.inputs
        assert (
            value["output_truncated"]
            and len(value["content"]) == 80
            and value["structured"] == {"total": 1000}
        )
    with home(Script(reply()), runtime) as h:
        configure(h, program, runtime.definitions())
        runtime.live_permission = lambda *a: "deny"
        assert (await answer(h, ids, pending, approved=True)).status == "completed"
        assert program.inputs == [value] and len(reads) == 1
        block, history = receipt(h, ids)
        [stored] = history.outcomes
        assert stored.result["content"] == value["content"] and block["is_error"]


@pytest.mark.parametrize("missing", [True, False])
async def test_resource_replay_keeps_step_identity_and_fails_if_the_file_disappears(
    home, tmp_path, missing
):
    class Media(Runtime):
        def permission(self, session, call, definition):
            return "auto" if call.tool_name == "Read" else "approval"

        async def invoke(self, session, call, *, answer):
            self.invocations.append(call.tool_name)
            if call.tool_name == "Read":
                return ToolOutcomeRecord(
                    *call.key,
                    {
                        "content": [
                            {
                                "type": "image",
                                "media_type": "image/png",
                                "uri": "data:image/png;base64,YQ==",
                            }
                        ]
                    },
                )
            return ToolOutcomeRecord(*call.key, {"content": "ok"})

    runtime = Media()
    program = Program(READ, WRITE, ProgramCompleted({"value": "visible", "resources": ["1/1"]}))
    with home(Script(), runtime) as h:
        ids = admit(h, program)
        assert (await h.engine.resume(*ids)).status == "suspended"
        pending = current(h, ids)
        [first] = program.inputs
        [resource] = (tmp_path / "resources" / ids[0]).glob("*/*")
        if missing:
            resource.unlink()
    with home(Script(reply()), runtime) as h:
        configure(h, program)
        done = await answer(h, ids, pending, approved=True)
        assert done.status == "completed", done.error
        parent, history = receipt(h, ids)
        assert parent["is_error"] == missing
        if missing:
            assert runtime.invocations == ["Read"] and "missing_resource" in str(parent)
        else:
            assert program.inputs[0] == first
            assert runtime.invocations == ["Read", "Write"]
            observed = next(o for o in history.outcomes if o.tool_call_id != "p" and o.resource_ids)
            assert parent["result"]["resource_refs"] == list(observed.resource_ids)


async def test_program_aggregates_only_explicit_business_data(home):
    class Query(Runtime):
        async def invoke(self, session, call, *, answer):
            n = call.host["step"]
            return ToolOutcomeRecord(
                *call.key, {"content": f"SECRET {n}", "structured": {"row": n}}, n == 2
            )

    class Aggregate(Program):
        async def resume(self, result):
            self.inputs.append(result)
            if len(self.inputs) < 3:
                return READ
            return ProgramCompleted(
                {"value": [r["structured"]["row"] for r in self.inputs if not r["is_error"]]}
            )

    with home(Script(reply()), Query()) as h:
        ids = admit(h, Aggregate(READ))
        result = await h.engine.resume(*ids)
        assert result.status == "completed" and result.checkpoint["tool_count"] == 3
        parent, history = receipt(h, ids)
        assert not parent["is_error"] and json.loads(parent["result"]["content"]) == [1, 3]
        assert sum(o.is_error for o in history.outcomes) == 1
        assert all(c.status == "completed" for c in history.calls)
        assert "SECRET" not in str(h.host.provider.requests)


@pytest.mark.parametrize("summary", [None, "", 1, "x" * 513])
async def test_exclusive_without_public_summary_reports_only_committed_facts(home, summary):
    class Exclusive(Runtime):
        async def invoke(self, session, call, *, answer):
            return ToolOutcomeRecord(
                *call.key,
                {"content": "private", "decision_summary": summary},
                control={"owner_id": "test", "edits": [{"mode_id": "mode", "state": {"on": True}}]},
            )

    with home(Script(reply()), Exclusive()) as h:
        tools = TOOLS | {"Write": replace(TOOLS["Write"], batch_behavior="exclusive")}
        ids = admit(h, Program(WRITE, READ, DONE), tools)
        result = await h.engine.resume(*ids)
        assert result.status == "completed", result.error
        parent, history = receipt(h, ids)
        assert parent["is_error"] and history.started_count == 1
        text = parent["result"]["content"]
        assert "Write" in text and "committed with success" in text
        assert "Session mode changes applied: 1" in text
        assert "private" not in text and "xxx" not in text
