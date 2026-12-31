"""Child execution, parent notification and durable result delivery."""

import asyncio
import sqlite3
from contextlib import aclosing, closing
from dataclasses import replace
from datetime import timedelta

import pytest

from ouro.bootstrap import build_engine
from ouro.kernel.errors import ConflictError
from ouro.kernel.ports.provider import ProviderStreamEvent
from ouro.kernel.session import QueuedInput
from ouro.server.routes import dispatch

from .support import Script
from .test_engine import call, reply
from .test_engine_extensions import measured, session


async def dispatch_child(engine, script):
    args = {"agent_id": "general", "task": "Work", "execution_mode": "async"}
    script.rounds.extend([measured(call("SpawnAgent", args)), reply("Dispatched.")])
    sid = await session(engine, "Dispatch.")
    assert (await engine.serve_one()).status == "completed"
    [link] = engine.agents.relations.list_delegations(sid)
    return sid, link


@pytest.mark.parametrize("followup", [False, True])
async def test_slow_child_cancellation_delivers_after_parent_finishes(tmp_path, followup):
    started = asyncio.Event()
    release = asyncio.Event()

    class Provider(Script):
        child = None

        async def stream(self, request):
            if request.header.context["session_id"] == self.child:
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    await release.wait()
                    raise
            async for chunk in super().stream(request):
                yield chunk

    script = Provider()
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid, link = await dispatch_child(engine, script)
        if followup:
            script.rounds.extend([reply("Initial result."), reply("Received.")])
            await engine.serve_one()
            await engine.serve_one()
            engine.agents.send(sid, link.delegation_id, "More.", steer=False, input_id="more")
        script.child = link.child_session_id
        args = {"delegation_id": link.delegation_id}
        async with aclosing(engine.observe(sid, "agents")) as updates:
            await anext(updates)
            child = asyncio.create_task(engine.serve_one())
            try:
                await asyncio.wait_for(started.wait(), 5)
                [running] = (await asyncio.wait_for(anext(updates), 3))["payload"]["nodes"]
                assert running["status"] == "running" and running["delivery_status"] is None
                current = engine.agents.relations.get_delegation(link.delegation_id)
                assert engine.agents.read(current)["terminal_status"] is None
                script.rounds.extend(
                    [measured(call("InterruptAgent", args)), reply("Interrupt requested.")]
                )
                await engine.sessions.enqueue(sid, QueuedInput({"text": "Stop the child."}))
                assert (await engine.serve_one()).status == "completed"
            finally:
                release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(child, 5)

        [node] = engine.agents.tree_snapshot(sid)["nodes"]
        assert node["status"] == "aborted" and node["delivery_status"] == "delivered"
        [entry] = engine.sessions.query.list_queued_inputs(sid)
        assert entry.payload["semantic_attributes"]["status"] == "aborted"
        script.rounds.extend([measured(call("InterruptAgent", args)), reply("Already stopped.")])
        assert (await engine.serve_one()).status == "completed"
        assert not engine.sessions.query.list_queued_inputs(sid)
        rows = engine.sessions.query.list_messages(sid).messages
        interrupts = [
            m.content[0]["status"]
            for m in rows
            if m.role == "tool_result" and m.content[0]["name"] == "InterruptAgent"
        ]
        assert interrupts == ["completed", "completed"]


@pytest.mark.parametrize("status", ["completed", "failed"])
async def test_child_followup_replaces_the_previous_terminal_status(tmp_path, status):
    script = Script()
    providers = {"default": lambda _: script}
    async with build_engine(tmp_path, providers=providers) as engine:
        sid, link = await dispatch_child(engine, script)
        engine.agents.interrupt(sid, link.delegation_id)
        assert engine.agents.tree_snapshot(sid)["nodes"][0]["status"] == "aborted"

    async with build_engine(tmp_path, providers=providers) as engine:
        args = {"delegation_id": link.delegation_id, "message": "Try again."}
        script.rounds.extend(
            [
                measured(call("SendAgentMessage", args)),
                reply("Sent."),
                reply("New result.")
                if status == "completed"
                else [ProviderStreamEvent("error", error="Unavailable")],
                reply("Received."),
            ]
        )
        assert (await engine.serve_one()).status == "completed"
        followup = await engine.runs.serve_one()
        assert followup.session_id == link.child_session_id
        [node] = engine.agents.tree_snapshot(sid)["nodes"]
        assert node["child_run_id"] == followup.run_id and node["status"] == status
        assert node["delivery_status"] is None
        current = engine.agents.relations.get_delegation(link.delegation_id)
        detail = engine.agents.read(current)
        assert detail["terminal_status"] == status
        if status == "completed":
            assert detail["final_text"] == "New result."
        else:
            assert detail["error"] == "Unavailable"
        await engine.recovery.recover()
        assert engine.agents.relations.get_delegation(link.delegation_id).status == status
        [entry] = engine.sessions.query.list_queued_inputs(sid)
        assert entry.payload["semantic_attributes"]["status"] == status
        if status == "completed":
            assert entry.payload["text"] == "New result."
        assert (await engine.serve_one()).status == "completed"
        await engine.recovery.recover()
        assert not engine.sessions.query.list_queued_inputs(sid)


@pytest.mark.parametrize("followup", [False, True])
async def test_continued_child_replaces_failed_result_once_across_restart(tmp_path, followup):
    script = Script()
    providers = {"default": lambda _: script}
    async with build_engine(tmp_path, providers=providers) as engine:
        sid, link = await dispatch_child(engine, script)
        if followup:
            script.rounds.extend([reply("Initial."), reply("Received.")])
            await engine.serve_one()
            await engine.serve_one()
            engine.agents.send(sid, link.delegation_id, "More.", steer=False, input_id="more")
        script.rounds.extend(
            [[ProviderStreamEvent("error", error="Unavailable")], reply("Failure seen.")]
        )
        failed = await engine.serve_one()
        [original] = engine.sessions.query.list_queued_inputs(sid)
        await engine.serve_one()
        script.rounds.append(reply("Recovered."))
        # Stop between the terminal commit and parent delivery.
        run = await engine.runs.run_next(link.child_session_id, continuation_epoch=0)
        assert run.run_id == failed.run_id and run.status == "completed"
        [node] = engine.agents.tree_snapshot(sid)["nodes"]
        assert node["delivery_status"] is None

    async with build_engine(tmp_path, providers=providers) as engine:
        current = engine.agents.relations.get_delegation(link.delegation_id)
        detail = engine.agents.read(current)
        assert current.status == "completed" and detail["error"] is None
        assert detail["final_text"] == "Recovered."
        [entry] = engine.sessions.query.list_queued_inputs(sid)
        assert entry.input_id != original.input_id and entry.payload["text"] == "Recovered."
        script.rounds.append(reply("Received."))
        await engine.serve_one()
        await engine.recovery.recover()
        assert not engine.sessions.query.list_queued_inputs(sid)


async def test_child_compaction_cannot_replace_or_redeliver_a_result(tmp_path):
    script = Script()
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid, link = await dispatch_child(engine, script)
        script.rounds.extend(
            [[ProviderStreamEvent("error", error="Unavailable")], reply("Received.")]
        )
        await engine.serve_one()
        await engine.serve_one()
        before = engine.agents.relations.get_delegation(link.delegation_id)
        run, _ = await engine.runs.compact(link.child_session_id)
        assert run.kind == "compaction"
        await engine.recovery.recover()
        assert engine.agents.relations.get_delegation(link.delegation_id) == before
        assert not engine.sessions.query.list_queued_inputs(sid)


async def test_followup_enqueue_and_delivery_flag_commit_together(tmp_path):
    script = Script()
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid, link = await dispatch_child(engine, script)
        script.rounds.extend([reply("Initial."), reply("Received."), reply("Follow-up.")])
        await engine.serve_one()
        await engine.serve_one()
        engine.agents.send(sid, link.delegation_id, "More.", steer=False, input_id="more")
        await engine.runs.serve_one()
        with closing(sqlite3.connect(tmp_path / "ouro.db")) as db:
            db.execute(
                "CREATE TRIGGER fail_delivery BEFORE INSERT ON queued_inputs "
                "BEGIN SELECT RAISE(ABORT, 'delivery failed'); END"
            )
            with pytest.raises(ConflictError, match="delivery failed"):
                await engine.recovery.recover()
            assert not engine.sessions.query.list_queued_inputs(sid)
            assert engine.agents.tree_snapshot(sid)["nodes"][0]["delivery_status"] is None
            db.execute("DROP TRIGGER fail_delivery")
        await engine.recovery.recover()
        await engine.recovery.recover()
        [entry] = engine.sessions.query.list_queued_inputs(sid)
        assert entry.payload["text"] == "Follow-up."
        assert engine.agents.tree_snapshot(sid)["nodes"][0]["delivery_status"] == "delivered"


async def test_latest_child_run_survives_clock_rollback(tmp_path, monkeypatch):
    script = Script()
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid, link = await dispatch_child(engine, script)
        script.rounds.extend([reply("Initial."), reply("Received."), reply("After rollback.")])
        first = await engine.serve_one()
        await engine.serve_one()
        start = engine.sessions.ledger.start_run

        def rollback(child, run, **kwargs):
            return start(
                child, replace(run, created_at=first.created_at - timedelta(seconds=1)), **kwargs
            )

        monkeypatch.setattr(engine.sessions.ledger, "start_run", rollback)
        engine.agents.send(sid, link.delegation_id, "More.", steer=False, input_id="more")
        followup = await engine.serve_one()
        current = engine.agents.relations.get_delegation(link.delegation_id)
        detail = engine.agents.read(current)
        assert detail["handle"]["child_run_id"] == followup.run_id
        assert detail["final_text"] == "After rollback."


@pytest.mark.parametrize("waiting", [False, True])
async def test_interrupt_endpoint_unblocks_sync_parent_without_wait(tmp_path, waiting):
    args = {"agent_id": "general", "task": "Work", "execution_mode": "sync"}
    script = Script(measured(call("SpawnAgent", args)))
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = await session(engine, "Delegate.")
        parent = await engine.serve_one()
        assert parent.suspend_reason == "child_wait"
        [link] = engine.agents.relations.list_delegations(sid)
        if waiting:
            script.rounds.append(measured(call("AskUser", {"questions": [QUESTION]})))
            assert (await engine.serve_one()).suspend_reason == "user_input"
        script.rounds.append(reply("Child stopped."))
        path = ["v1", "delegations", link.delegation_id, "interrupt"]
        handle = await dispatch(engine, "POST", path, {}, {})
        assert handle["status"] == "aborted"
        assert engine.sessions.query.get_run(sid, parent.run_id).status == "completed"
        assert not engine.agents.interactions(sid)


QUESTION = {
    "id": "scope",
    "header": "Scope",
    "question": "Which scope?",
    "options": [{"label": name, "description": name} for name in ("Local", "Global")],
}


async def test_agent_observer_sees_answered_child_running_before_completion(tmp_path):
    started = asyncio.Event()
    release = asyncio.Event()

    class Provider(Script):
        pause = False

        async def stream(self, request):
            if self.pause:
                started.set()
                await release.wait()
            async for chunk in super().stream(request):
                yield chunk

    script = Provider()
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid, _ = await dispatch_child(engine, script)
        script.rounds.append(measured(call("AskUser", {"questions": [QUESTION]})))
        assert (await engine.serve_one()).suspend_reason == "user_input"
        [pending] = engine.agents.interactions(sid)
        script.rounds.append(reply("Done."))
        script.pause = True
        async with aclosing(engine.observe(sid, "agents")) as updates:
            await anext(updates)
            answer = {"kind": "answer", "value": {"answers": {"scope": ["Local"]}}}
            task = asyncio.create_task(engine.resolve_interaction(sid, pending, answer))
            try:
                await asyncio.wait_for(started.wait(), 5)
                tree = (await asyncio.wait_for(anext(updates), 3))["payload"]
                assert tree["nodes"][0]["status"] == "running"
                assert tree["pending_interaction_count"] == 0
            finally:
                release.set()
                await task


@pytest.mark.parametrize("waiting", [False, True])
async def test_interrupt_tool_settles_inline_before_parent_resumes(tmp_path, waiting):
    observed = []

    class Provider(Script):
        watch = False

        async def stream(self, request):
            if self.watch and len(self.rounds) == 1:
                observed.extend(engine.agents.tree_snapshot(sid)["nodes"])
            async for event in super().stream(request):
                yield event

    script = Provider()
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid, link = await dispatch_child(engine, script)
        if waiting:
            script.rounds.append(measured(call("AskUser", {"questions": [QUESTION]})))
            assert (await engine.serve_one()).suspend_reason == "user_input"
        script.watch = True
        script.rounds.extend(
            [
                measured(call("InterruptAgent", {"delegation_id": link.delegation_id})),
                reply("Stopped."),
            ]
        )
        await engine.sessions.enqueue(sid, QueuedInput({"text": "Stop the child."}))
        assert (await engine.continue_session(sid)).status == "completed"
        [node] = observed
        assert node["status"] == "aborted" and node["delivery_status"] == "delivered"
        assert not engine.agents.interactions(sid)
