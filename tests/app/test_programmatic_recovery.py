"""Kill the whole host at real durable boundaries and resume from SQLite alone."""

import asyncio
import json
import multiprocessing
import os
from dataclasses import replace
from unittest.mock import patch

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.app.execution.programmatic import Programs
from ouro.kernel.ports.extensions import HookRegistration
from ouro.kernel.tool import ToolOutcomeRecord
from tests.app.support import Harness, Host, Runtime, Script, reply
from tests.app.test_programmatic import (
    DONE,
    READ,
    TOOLS,
    WRITE,
    Program,
    admit,
    answer,
    configure,
    current,
    receipt,
)


def _crash(home, boundary):
    class External(Runtime):
        async def invoke(self, session, call, *, answer):
            if call.tool_name == "Read":
                return await super().invoke(session, call, answer=answer)
            with (home / "external").open("a") as f:
                f.write("effect\n")
            if boundary == "effect":
                os._exit(37)
            return ToolOutcomeRecord(
                *call.key,
                {"content": "private document", "decision_summary": "Option B selected."},
                control={"owner_id": "test", "edits": [{"mode_id": "mode", "state": {"on": True}}]},
            )

    async def interrupt(session, data):
        (home / "hook").write_text("started")
        os._exit(37)

    async def run():
        with SQLiteStore(home) as store:
            h = Harness(store, Host(Script()), External())
            if boundary == "hook":
                h.host.hooks = [HookRegistration("after_tool_call", "test", interrupt)]
            if boundary == "approval":
                h.runtime.policy = "approval"
            if boundary == "stopped":
                ids = json.loads((home / "ids").read_text())
                configure(h, Program(WRITE, DONE))
            else:
                tools = TOOLS.copy()
                if boundary == "exclusive":
                    tools["Write"] = replace(TOOLS["Write"], batch_behavior="exclusive")
                ids = admit(h, Program(WRITE, READ, DONE), tools)
                (home / "ids").write_text(json.dumps(ids))
            commit = store.ledger.commit_tool_batch

            def record(*args, **kwargs):
                commit(*args, **kwargs)
                statuses = {c.status for c in kwargs.get("calls", ())}
                if (
                    boundary in {"ready", "running"}
                    and boundary in statuses
                    or boundary == "approval"
                    and "waiting_approval" in statuses
                    or boundary == "outcome"
                    and kwargs.get("outcomes")
                    or boundary in {"exclusive", "settled", "stopped"}
                    and kwargs.get("complete_batch_id")
                    and not kwargs.get("messages")
                    or boundary == "receipt"
                    and kwargs.get("messages")
                ):
                    os._exit(37)

            with patch.object(store.ledger, "commit_tool_batch", record):
                await h.engine.resume(*ids)

    asyncio.run(run())


async def crash(home, boundary):
    proc = multiprocessing.get_context("spawn").Process(target=_crash, args=(home, boundary))
    proc.start()
    try:
        await asyncio.to_thread(proc.join, 20)
        assert proc.exitcode == 37
    finally:
        if proc.is_alive():
            proc.terminate()
            await asyncio.to_thread(proc.join, 5)
        proc.close()


@pytest.mark.parametrize(
    "boundary",
    [
        "ready",
        "running",
        "effect",
        "outcome",
        "hook",
        "stopped",
        "settled",
        "exclusive",
        "receipt",
        "approval",
    ],
)
async def test_program_process_restart(tmp_path, home, boundary):
    if boundary == "stopped":
        await crash(tmp_path, "hook")
    await crash(tmp_path, boundary)
    ids = json.loads((tmp_path / "ids").read_text())
    hooks = []

    async def observe(session, data):
        hooks.append(data["name"])

    with home(Script(reply())) as h:
        program = Program(WRITE, READ, DONE)
        configure(h, program)
        h.host.hooks = [HookRegistration("after_tool_call", "test", observe)]
        started_at = (
            receipt(h, ids)[0]["started_at"]
            if boundary == "receipt"
            else h.store.query.get_run(*ids).checkpoint["program"]["started_at"]
        )
        if boundary == "receipt":
            with patch.object(h.store.tool_history, "list_calls", side_effect=AssertionError):
                result = await h.engine.resume(*ids)
        elif boundary == "approval":
            h.runtime.policy = "approval"
            pending = current(h, ids)
            h.runtime.permission = lambda s, c, d: "approval" if c.tool_name == "Write" else "auto"
            result = await answer(h, ids, pending, approved=True, arguments={"path": "edited"})
            assert h.runtime.invocations[0][0].arguments == {"path": "edited"}
        else:
            result = await h.engine.resume(*ids)
        assert result.status == "completed", result.error
        parent, history = receipt(h, ids)
        assert parent["started_at"] == started_at
        assert result.checkpoint["tool_count"] == history.started_count
        assert "private document" not in str(parent)
        observed = boundary in {"outcome", "hook", "stopped", "settled", "exclusive", "receipt"}
        assert bool(h.sessions.get(ids[0]).modes.modes) == (
            observed and boundary not in {"hook", "stopped"}
        )
        assert parent["is_error"] == (boundary not in {"outcome", "settled", "receipt", "approval"})
        assert (
            program.starts
            == program.closes
            == int(boundary in {"outcome", "settled", "exclusive", "approval"})
        )
        assert [c.tool_name for c, _ in h.runtime.invocations] == {
            "outcome": ["Read"],
            "settled": ["Read"],
            "approval": ["Write", "Read"],
        }.get(boundary, [])
        assert hooks == {
            "outcome": ["Write", "Read"],
            "settled": ["Read"],
            "approval": ["Write", "Read"],
        }.get(boundary, [])
        if observed or boundary == "effect":
            assert (tmp_path / "external").read_text() == "effect\n"
        else:
            assert not (tmp_path / "external").exists()
        if boundary == "exclusive":
            assert "committed" in str(parent) and "Option B selected" in str(parent)
        if boundary in ("hook", "stopped"):
            assert (tmp_path / "hook").exists() and "Settlement interrupted" in str(parent)
        if boundary in ("effect", "running"):
            assert "unknown" in str(parent)


@pytest.mark.parametrize("boundary", ["runtime", "hook", "step", "publish", "published"])
async def test_failed_run_continues_from_confirmed_commit_only(home, boundary):
    runtime = Runtime()
    program = Program(WRITE, DONE)
    hooks = []

    async def after(s, data):
        hooks.append(data["name"])
        if boundary == "hook":
            raise RuntimeError("interrupted during callback")

    with home(Script(), runtime) as h:
        ids = admit(h, program)
        if boundary == "runtime":
            h.pipeline.programs = None
        if boundary == "hook":
            h.host.hooks = [HookRegistration("after_tool_call", "test", after)]
        commit = h.store.ledger.commit_tool_batch

        def fail(*args, **kwargs):
            if (
                kwargs.get("complete_batch_id")
                and not kwargs.get("messages")
                and boundary == "step"
            ):
                raise RuntimeError("before step commit")
            if kwargs.get("messages") and boundary == "publish":
                raise RuntimeError("before parent commit")
            commit(*args, **kwargs)
            if kwargs.get("messages") and boundary == "published":
                raise RuntimeError("after parent commit")

        with patch.object(h.store.ledger, "commit_tool_batch", fail):
            failed = await h.engine.resume(*ids)
        assert failed.termination_reason == "failed"
        assert failed.checkpoint["error_code"] == "tool_execution_failed"
        assert len(runtime.invocations) == int(boundary != "runtime")
        if boundary == "published":
            receipt(h, ids)
        else:
            assert not [
                m for m in h.store.query.list_messages(ids[0]).messages if m.role == "tool_result"
            ]
    with home(Script(reply()), runtime) as h:
        configure(h, program)
        h.host.hooks = [HookRegistration("after_tool_call", "test", after)]
        done = await h.engine.run_next(ids[0], continuation_epoch=0)
        assert done.status == "completed", done.error
        assert done.run_id == ids[1] and done.checkpoint["tool_count"] == 1
        assert "error_code" not in done.checkpoint
        block, _ = receipt(h, ids)
        assert block["is_error"] == (boundary == "hook")
        assert len(runtime.invocations) == 1
        assert hooks == (["Write"] if boundary in {"runtime", "step", "hook"} else [])
        assert program.starts == program.closes


async def test_abort_cannot_partially_publish_a_parent(home, tmp_path):
    import sqlite3
    from contextlib import closing

    from ouro.kernel.errors import ConflictError

    with home(Script(reply())) as h:
        program = Program(WRITE, DONE)
        ids = admit(h, program)
        h.runtime.policy = "approval"
        assert (await h.engine.resume(*ids)).status == "suspended"
        pending = current(h, ids)
        with closing(sqlite3.connect(tmp_path / "ouro.db")) as db, db:
            db.execute(
                "CREATE TRIGGER stop_parent BEFORE INSERT ON tool_calls "
                "WHEN NEW.tool_name='RunCode' BEGIN SELECT RAISE(ABORT,'rollback parent'); END"
            )
        with pytest.raises(ConflictError, match="rollback parent"):
            await h.engine.abort(*ids)
        assert current(h, ids) == pending
        assert not [
            m for m in h.store.query.list_messages(ids[0]).messages if m.role == "tool_result"
        ]
        with closing(sqlite3.connect(tmp_path / "ouro.db")) as db, db:
            db.execute("DROP TRIGGER stop_parent")
        assert (await h.engine.abort(*ids)).termination_reason == "aborted"
        assert receipt(h, ids)[0]["status"] == "aborted"


async def test_sync_agent_finishes_on_one_worker_and_resumes_same_program_step(tmp_path):
    from ouro.bootstrap import build_engine
    from ouro.kernel.ports.provider import StreamChunk
    from ouro.kernel.ports.tools import ToolRequest
    from ouro.kernel.session import SessionMeta, SessionUiMeta
    from tests.app.test_engine import call
    from tests.app.test_programmatic import seed

    question = {
        "id": "scope",
        "header": "Scope",
        "question": "Which scope?",
        "options": [{"label": v, "description": v} for v in ("Local", "Global")],
    }
    script = Script(
        [call("AskUser", {"questions": [question]}), StreamChunk("done")],
        reply("PRIVATE ANSWER"),
        reply("Done."),
    )
    program = Program(
        ToolRequest(
            "SpawnAgent", {"agent_id": "general", "execution_mode": "sync", "task": "Check scope."}
        ),
        DONE,
    )
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = engine.sessions.create(
            SessionMeta(approval_mode="auto"), SessionUiMeta()
        ).meta.session_id
        pipeline = engine.runs.pipeline
        pipeline.programs = Programs(lambda: program)
        async with engine.runs.open_attempt(sid) as attempt:
            _, rid = seed(pipeline.ledger, sid, attempt.snapshot.tools)
        parent = await engine.runs.resume(sid, rid)
        assert parent.suspend_reason == "child_wait", parent.error
        [step] = pipeline.query.get_active_tool_batch(sid, rid).calls
        engine.start_workers(1)
        async with asyncio.timeout(10):
            with engine.events.subscribe(sid, {}, include_deltas=False) as updates:
                while not (pending := engine.agents.interactions(sid)):
                    await updates.get()
        [interaction] = pending
        assert interaction.delegation_id == step.interaction["delegation_id"]
        await engine.resolve_interaction(
            sid, interaction, {"kind": "answer", "value": {"answers": {"scope": ["Local"]}}}
        )
        end = pipeline.query.get_run(sid, rid)
        assert end.status == "completed", end.error
        assert end.checkpoint["tool_count"] == 1 and program.starts == program.closes == 2
        [value] = program.inputs
        assert "PRIVATE ANSWER" in value["content"]
        assert value["structured"]["handle"]["delegation_id"] == interaction.delegation_id
        assert len(script.requests) == 3 and "PRIVATE ANSWER" not in str(script.requests[-1])


@pytest.mark.parametrize("takeover", [True, False])
@pytest.mark.parametrize("reason", ["unknown", "hook"])
async def test_closing_stopped_parent_preserves_warning(home, reason, takeover):
    from ouro.kernel.session import QueuedInput

    class Uncertain(Runtime):
        async def invoke(self, session, call, *, answer):
            if reason == "unknown":
                raise RuntimeError("lost response")
            return await super().invoke(session, call, answer=answer)

    async def interrupted(session, data):
        raise RuntimeError("interrupted callback")

    with home(Script(reply()), Uncertain()) as h:
        ids = admit(h, Program(WRITE, DONE))
        h.host.hooks = [HookRegistration("after_tool_call", "test", interrupted)]
        if reason == "hook":
            first = await h.engine.resume(*ids)
            assert first.termination_reason == "failed"
            assert first.checkpoint["settling_batch_id"]

        commit = h.store.ledger.commit_tool_batch

        def stop_before_parent(*args, **kwargs):
            if kwargs.get("messages"):
                assert not h.store.query.get_active_tool_batch(*ids)
                if takeover:
                    raise RuntimeError("interrupted before publishing")
                raise asyncio.CancelledError
            commit(*args, **kwargs)

        async def drive():
            if reason == "unknown":
                return await h.engine.resume(*ids)
            return await h.engine.run_next(ids[0], continuation_epoch=0)

        with patch.object(h.store.ledger, "commit_tool_batch", stop_before_parent):
            if takeover:
                stopped = await drive()
                assert stopped.termination_reason == "failed"
                assert stopped.checkpoint["program"]["stop"]
            else:
                with pytest.raises(asyncio.CancelledError):
                    await drive()
        if takeover:
            await h.sessions.enqueue(ids[0], QueuedInput({"text": "replacement"}))
            assert (await h.engine.run_next(ids[0])).status == "completed"
        parent, _ = receipt(h, ids)
        assert parent["status"] == "aborted"
        warning = "External hook effects unknown" if reason == "hook" else "Outcome unknown"
        assert warning in parent["result"]["content"]
