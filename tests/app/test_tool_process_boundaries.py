"""Cold execution recovery at the SQLite commit and external effect boundaries."""

import asyncio
import multiprocessing
import os
import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.ports.extensions import HookRegistration
from ouro.kernel.ports.provider import StreamChunk
from ouro.kernel.ports.tools import ToolWait
from ouro.kernel.session import QueuedInput
from ouro.kernel.tool import ToolDefinition, ToolOutcomeRecord
from tests.app.support import Harness, Host, Runtime, Script, reply, tool_call


def crash_at(home, sid, boundary, question, known):
    class External(Runtime):
        async def invoke(self, session, call, *, answer):
            if call.tool_name == "Question":
                return ToolWait("waiting_user", {"question": "Proceed?"})
            if call.tool_name == "Observed":
                return ToolOutcomeRecord(
                    call.batch_id,
                    call.tool_call_id,
                    1,
                    {"content": "confirmed observation"},
                    control={"owner_id": "test", "edits": []},
                )
            with (home / "external").open("ab") as target:
                target.write(b"effect\n")
            if boundary == "before_outcome":
                os._exit(37)
            return ToolOutcomeRecord(
                call.batch_id, call.tool_call_id, 1, {"content": "confirmed effect"}
            )

    async def run():
        calls = (["Observed"] if known else []) + (["Question"] if question else []) + ["External"]
        if boundary == "between_groups":
            calls.append("Later")
        chunks = [tool_call(name, name, index) for index, name in enumerate(calls)]
        host = Host(Script([*chunks, StreamChunk("done")]))
        host.tools = {name: ToolDefinition(name, name, batch_behavior="parallel") for name in calls}
        if boundary == "after_hook":

            async def record_hook(session, payload):
                with (home / "hook").open("ab") as target:
                    target.write(b"callback\n")
                os._exit(37)

            host.hooks = [HookRegistration("after_tool_call", "test", record_hook)]
        if boundary == "between_groups":
            host.tools["Later"] = ToolDefinition("Later", "later")
        with SQLiteStore(home) as store:
            harness = Harness(store, host, External())
            commit = store.ledger.commit_tool_batch

            def record(*args, **kwargs):
                commit(*args, **kwargs)
                statuses = {c.status for c in kwargs.get("calls", ())}
                if (
                    (boundary == "before_start" and "ready" in statuses)
                    or (boundary == "after_start" and "running" in statuses)
                    or (boundary == "after_outcome" and kwargs.get("outcomes"))
                    or (boundary in {"after_frame", "between_groups"} and kwargs.get("messages"))
                ):
                    os._exit(37)

            with patch.object(store.ledger, "commit_tool_batch", record):
                await harness.sessions.enqueue(sid, QueuedInput({"text": "Check the effect"}))
                await harness.engine.serve_one()

    asyncio.run(run())


async def crash_process(home, sid, boundary, *, question=False, known=False):
    process = multiprocessing.get_context("spawn").Process(
        target=crash_at, args=(home, sid, boundary, question, known)
    )
    process.start()
    try:
        await asyncio.to_thread(process.join, 20)
        assert process.exitcode == 37
    finally:
        if process.is_alive():
            process.terminate()
            await asyncio.to_thread(process.join, 5)
        process.close()


@pytest.mark.parametrize(
    "boundary", ["before_start", "after_start", "before_outcome", "after_outcome", "after_frame"]
)
async def test_cold_process_recovery_distinguishes_unstarted_unknown_and_observed_effects(
    tmp_path, home, boundary
):
    with home(Script()) as h:
        sid = h.create()
    await crash_process(tmp_path, sid, boundary)
    with home(Script(reply())) as h:
        h.host.tools["External"] = ToolDefinition("External", "External")
        rid = h.sessions.get(sid).state.active_run_id
        before = [m for m in h.store.query.list_messages(sid).messages if m.role == "tool_result"]
        assert len(before) == int(boundary == "after_frame")
        end = await h.engine.resume(sid, rid)
        assert end.status == "completed", end.error
        receipts = [m for m in h.store.query.list_messages(sid).messages if m.role == "tool_result"]
        assert len(receipts) == 1
        if before:
            assert before == receipts
        content = receipts[0].content[0]["result"]["content"]
        expected = {
            "before_start": "interrupted before start",
            "after_start": "outcome is unknown",
            "before_outcome": "outcome is unknown",
            "after_outcome": "confirmed effect",
            "after_frame": "confirmed effect",
        }
        assert expected[boundary] in content
        assert not h.runtime.invocations
        with closing(sqlite3.connect(tmp_path / "ouro.db")) as db:
            assert db.execute(
                "SELECT count(*) FROM tool_calls WHERE started_at IS NOT NULL"
            ).fetchone()[0] == int(boundary != "before_start")
            assert db.execute("SELECT count(*) FROM tool_outcomes").fetchone()[0] == int(
                boundary in {"after_outcome", "after_frame"}
            )
    target = tmp_path / "external"
    assert (target.read_bytes() if target.exists() else b"") == (
        b"effect\n" if boundary in {"before_outcome", "after_outcome", "after_frame"} else b""
    )


@pytest.mark.parametrize("known", [False, True])
@pytest.mark.parametrize("answer_immediately", [False, True])
async def test_cold_answer_preserves_question_and_reports_inflight_sibling_once(
    tmp_path, home, known, answer_immediately
):
    with home(Script()) as h:
        sid = h.create()
    await crash_process(tmp_path, sid, "before_outcome", question=True, known=known)
    with home(Script(reply())) as h:
        rid = h.sessions.get(sid).state.active_run_id
        if not answer_immediately:
            parked = await h.engine.resume(sid, rid)
            assert parked.status == "suspended" and parked.suspend_reason == "user_input"
        batch = h.store.query.get_active_tool_batch(sid, rid)
        question = next(c for c in batch.calls if c.tool_name == "Question")
        assert question.interaction["question"] == "Proceed?"
        h.host.tools["Question"] = ToolDefinition("Question", "Question", batch_behavior="parallel")
        end = await h.engine.resume(
            sid,
            rid,
            expected_call=question,
            answers={"Question": {"kind": "answer", "value": "yes"}},
        )
        assert end.status == "completed", end.error
        messages = h.store.query.list_messages(sid).messages
        results = [m.content[0] for m in messages if m.role == "tool_result"]
        assert [b["name"] for b in results] == (["Observed"] if known else []) + [
            "Question",
            "External",
        ]
        assert results[-2]["result"]["content"] == "yes"
        assert "outcome is unknown" in results[-1]["result"]["content"]
        if known:
            assert results[0]["result"]["content"] == "confirmed observation"
        assert (
            sum(
                m.role == "harness" and "ToolBusinessEffectsNotApplied" in m.content
                for m in messages
            )
            == 0
        )
        with closing(sqlite3.connect(tmp_path / "ouro.db")) as db:
            assert (
                db.execute(
                    "SELECT count(*) FROM tool_outcomes WHERE tool_call_id='External'"
                ).fetchone()[0]
                == 0
            )
        assert not h.runtime.invocations
        assert (tmp_path / "external").read_bytes() == b"effect\n"


async def test_cold_recovery_after_first_commit_before_next_batch(home, tmp_path):
    with home(Script()) as h:
        sid = h.create()
    await crash_process(tmp_path, sid, "between_groups")
    with home(Script(reply())) as h:
        run = h.store.query.get_run(sid)
        assert run.checkpoint["next_index"] == 1
        assert h.store.query.get_active_tool_batch(sid, run.run_id) is None
        first = h.store.query.list_messages(sid).messages[-1]
        assert first.content[0]["name"] == "External"
        h.host.tools["Later"] = ToolDefinition("Later", "later")
        done = await h.engine.resume(sid, run.run_id)
        assert done.status == "completed", done.error
        assert done.checkpoint["tool_count"] == 2
        assert [c.tool_name for c, _ in h.runtime.invocations] == ["Later"]
        results = [m for m in h.store.query.list_messages(sid).messages if m.role == "tool_result"]
        assert results[0] == first and results[1].turn_id == first.turn_id and len(results) == 2
        assert (tmp_path / "external").read_bytes() == b"effect\n"


async def test_callback_process_exit_keeps_confirmed_outcome_without_replaying_hook(home, tmp_path):
    with home(Script()) as h:
        sid = h.create()
    await crash_process(tmp_path, sid, "after_hook")
    with home(Script(reply())) as h:

        async def unexpected(session, payload):
            pytest.fail("must not replay an uncertain callback")

        h.host.hooks = [HookRegistration("after_tool_call", "test", unexpected)]
        run = h.store.query.get_run(sid)
        assert run.checkpoint["settling_batch_id"]
        done = await h.engine.resume(sid, run.run_id)
        assert done.status == "completed" and done.checkpoint["tool_count"] == 1
        messages = h.store.query.list_messages(sid).messages
        [result] = [m.content[0] for m in messages if m.role == "tool_result"]
        assert result["result"]["content"] == "confirmed effect" and not result["is_error"]
        assert sum("ToolHookOutcomeUnknown" in m.text for m in messages) == 1
        assert not any("ToolBusinessEffectsNotApplied" in m.text for m in messages)
        assert not h.runtime.invocations
        assert (tmp_path / "hook").read_bytes() == b"callback\n"
