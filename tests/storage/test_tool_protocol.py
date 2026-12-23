"""Portable execution facts and archive round-trip boundaries."""

import io
import json
from dataclasses import replace
from unittest.mock import patch
from zipfile import ZipFile

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.errors import ConflictError, InvalidBundleError
from ouro.kernel.run import RunRecord
from ouro.kernel.session import ActiveMode, ModeMutation, QueuedInput
from ouro.kernel.tool import ToolCallRecord, ToolDefinition, ToolOutcomeRecord
from ouro.kernel.values import now
from tests.app.support import Harness, Host, Runtime, Script, reply
from tests.app.test_tool_submissions import ApproveB, request


def manifest(store, sid):
    with store.query.export_session_bundle(sid) as stream, ZipFile(stream) as z:
        return json.loads(z.read("manifest.json"))


def bundle(data):
    stream = io.BytesIO()
    with ZipFile(stream, "w") as z:
        z.writestr("manifest.json", json.dumps(data))
    stream.seek(0)
    return stream


def test_new_business_failure_and_host_rejection_round_trip_separately(store, sid, tmp_path):
    run = store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
    started = ToolCallRecord("b", "edit", 1, "Edit", status="running", started_at=now()).with_host()
    denied = ToolCallRecord("b", "deny", 2, "Write").failure("permission_denied", "denied")
    observation = ToolOutcomeRecord(*started.key, {"changed": False}, True)
    store.ledger.commit_tool_batch(sid, run, calls=(started, denied), outcomes=())
    with pytest.raises(ConflictError):
        store.ledger.commit_tool_batch(
            sid, run, calls=(replace(started, status="completed"),), outcomes=()
        )
    store.ledger.commit_tool_batch(
        sid, run, calls=(replace(started, status="completed"),), outcomes=(observation,)
    )
    for call in (started, denied):
        with pytest.raises(ConflictError):
            store.ledger.commit_tool_batch(sid, run, calls=(replace(call, attempt=2),), outcomes=())
    store.ledger.commit_tool_batch(sid, run, calls=(), outcomes=(), complete_batch_id="b")
    store.ledger.finish_run(sid, run.transition("completed"))
    data = manifest(store, sid)
    with SQLiteStore(tmp_path / "dest") as dest:
        dest.query.import_session_bundle(bundle(data))
        view = dest.tool_history.list_calls(sid, run.run_id, "b")
        assert [c.status for c in view.calls] == ["completed", "failed"]
        assert [c.started_at for c in view.calls] == [started.started_at, None]
        assert view.outcomes == (observation,)


@pytest.mark.parametrize("missing", ["start", "outcome"])
def test_archive_rejects_incomplete_dispatch_evidence(store, sid, tmp_path, missing):
    run = store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
    call = ToolCallRecord("b", "read", 1, "Read").with_host().start()
    store.ledger.commit_tool_batch(sid, run, calls=(call,), outcomes=())
    store.ledger.commit_tool_batch(
        sid, run, calls=(), outcomes=(ToolOutcomeRecord(*call.key, {}),), complete_batch_id="b"
    )
    store.ledger.finish_run(sid, run.transition("completed"))
    data = manifest(store, sid)
    records = data["data"]["records"]
    if missing == "start":
        records["tool_calls"][0]["started_at"] = None
    else:
        records["tool_outcomes"].clear()
    with SQLiteStore(tmp_path / "dest") as dest, pytest.raises(InvalidBundleError):
        dest.query.import_session_bundle(bundle(data))


def test_zero_message_completion_checks_batch_and_rolls_back_progress_and_modes(store, sid):
    run = store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
    call = ToolCallRecord("batch", "call", 0, "T", status="running", started_at=now()).with_host(
        submission_id="s", parent_call_id="p", step=1
    )
    store.ledger.commit_tool_batch(sid, run, calls=(call,), outcomes=())
    done = replace(run, checkpoint={"next_index": 1})

    def close(batch_id, expected):
        store.ledger.commit_tool_batch(
            sid,
            done,
            calls=(),
            outcomes=(),
            complete_batch_id=batch_id,
            mode_updates=(ModeMutation("mode", expected, ActiveMode("mode", "owner", "version")),),
        )

    with pytest.raises(ConflictError):
        close("batch", None)
    store.ledger.commit_tool_batch(
        sid,
        run,
        calls=(replace(call, status="completed"),),
        outcomes=(ToolOutcomeRecord(*call.key, {"ok": True}),),
    )
    for args in [("wrong", None), ("batch", "stale")]:
        with pytest.raises(ConflictError):
            close(*args)
        assert store.query.get_active_tool_batch(sid, run.run_id)
        assert not store.query.get_session(sid).modes.modes
        assert store.query.get_run(sid, run.run_id).checkpoint is None
    close("batch", None)
    with pytest.raises(ConflictError):
        close("batch", None)
    assert store.query.get_active_tool_batch(sid, run.run_id) is None
    assert not store.query.list_messages(sid).messages
    assert store.query.get_session(sid).modes.modes[0].mode_id == "mode"
    assert store.query.get_run(sid, run.run_id).checkpoint == done.checkpoint
    assert store.tool_history.list_calls(sid, run.run_id, "s", parent_call_id="p").outcomes
    assert not store.tool_history.list_calls(sid, run.run_id, "s", parent_call_id="q").calls


async def test_suspended_exchange_resumes_after_archive_import(tmp_path):
    host = Host(Script(request("A", "B", "C"), reply()))
    host.tools = {n: ToolDefinition(n, n) for n in "ABC"}
    runtime = ApproveB()
    with SQLiteStore(tmp_path / "source") as source:
        h = Harness(source, host, runtime)
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "start"}))
        run = await h.engine.serve_one()
        [waiting] = source.query.get_active_tool_batch(sid, run.run_id).calls
        data = manifest(source, sid)
    with SQLiteStore(tmp_path / "good") as copy:
        copy.query.import_session_bundle(bundle(data))
        h = Harness(copy, host, runtime)
        done = await h.engine.resume(
            sid, run.run_id, expected_call=waiting, answers={"B": {"approved": True}}
        )
        assert done.status == "completed", done.error
        assert [c.tool_name for c, _ in runtime.invocations] == list("ABC")


async def test_paused_program_can_be_imported_before_source_validation(tmp_path):
    from ouro.app.execution.limits import RunLimits
    from ouro.app.execution.programmatic import Programs
    from ouro.kernel.ports.provider import StreamChunk
    from tests.app.support import program_directory
    from tests.app.test_engine import call

    def unexpected():
        pytest.fail("invalid code must never enter the interpreter")

    programs = Programs(unexpected, program_directory)
    request = [call("RunCode", {"code": ""}), StreamChunk("done")]
    with SQLiteStore(tmp_path / "source") as store:
        h = Harness(store, Host(Script(request)), Runtime())
        h.host.tools = {"Read": ToolDefinition("Read", "Read")}
        h.pipeline.programs = programs
        h.pipeline.limits = RunLimits(
            store.usage, lambda s, r, model: None if model else "elapsed_time"
        )
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "Inspect."}))
        run = await h.engine.serve_one()
        assert run.termination_reason == "paused"
        assert "started_at" not in run.checkpoint["program"]
        data = manifest(store, sid)
    with SQLiteStore(tmp_path / "copy") as store:
        store.query.import_session_bundle(bundle(data))
        h = Harness(store, Host(Script(reply())), Runtime())
        h.pipeline.programs = programs
        done = await h.engine.run_next(sid, continuation_epoch=0)
        assert done.status == "completed", done.error
        [receipt] = [
            m.content[0] for m in store.query.list_messages(sid).messages if m.role == "tool_result"
        ]
        assert receipt["result"]["structured"]["error_code"] == "invalid_code"
        assert receipt["started_at"] and receipt["result"]["ended_at"]
        assert not h.runtime.invocations


@pytest.mark.parametrize("legacy", [False, True])
async def test_program_bundle_rebuilds_pending_steps_on_import(tmp_path, legacy):
    from tests.app.test_programmatic import (
        DONE,
        READ,
        WRITE,
        Program,
        admit,
        answer,
        configure,
        current,
        receipt,
    )

    runtime = Runtime()
    runtime.permission = lambda s, c, d: "auto" if c.tool_name == "Read" else "approval"
    program = Program(READ, WRITE, DONE)
    with SQLiteStore(tmp_path / "source") as store:
        h = Harness(store, Host(Script()), runtime)
        ids = admit(h, program)
        suspended = await h.engine.resume(*ids)
        assert suspended.status == "suspended"
        started_at = suspended.checkpoint["program"]["started_at"]
        waiting = current(h, ids)
        data = manifest(store, ids[0])
    if legacy:
        # A program already waiting for approval before timing was recorded.
        [run] = data["data"]["records"]["runs"]
        checkpoint = json.loads(run["checkpoint_json"])
        del checkpoint["program"]["started_at"]
        run["checkpoint_json"] = json.dumps(checkpoint)
        started_at = None
    with SQLiteStore(tmp_path / "good") as store:
        with patch("ouro.kernel.program.project", side_effect=AssertionError):
            store.query.import_session_bundle(bundle(data))
        h = Harness(store, Host(Script(reply())), runtime)
        configure(h, program)
        end = await answer(h, ids, waiting, approved=True, arguments={"path": "b"})
        assert end.status == "completed", end.error
        parent, history = receipt(h, ids)
        assert not parent["is_error"] and parent["started_at"] == started_at
        assert end.checkpoint["tool_count"] == history.started_count == 2
        assert [c.arguments for c, _ in runtime.invocations] == [{}, {"path": "b"}]
        closed = manifest(store, ids[0])
    with SQLiteStore(tmp_path / "closed") as store:
        store.query.import_session_bundle(bundle(closed))
        restored = Harness(store, Host(Script()), runtime)
        imported, history = receipt(restored, ids)
        assert imported["started_at"] == started_at and history.started_count == 2
        assert imported["result"].get("ended_at") == parent["result"].get("ended_at")


async def test_timed_program_cannot_receive_a_late_tool_observation(store):
    from tests.app.test_programmatic import DONE, WRITE, Program, admit, receipt

    h = Harness(store, Host(Script()), Runtime())
    h.runtime.policy = "approval"
    ids = admit(h, Program(WRITE, DONE))
    assert (await h.engine.resume(*ids)).suspend_reason == "approval"
    end = await h.engine.abort(*ids)
    block, history = receipt(h, ids)
    assert block["started_at"] and history.started_count == 0
    [parent] = [call for call in history.calls if call.host.get("program_parent")]
    with pytest.raises(ConflictError):
        store.ledger.commit_tool_batch(
            ids[0], end, calls=(), outcomes=(ToolOutcomeRecord(*parent.key, {"content": "late"}),)
        )
    assert not receipt(h, ids)[1].outcomes


async def test_imported_approval_cannot_authorize_the_next_resume(tmp_path):
    from tests.app.test_programmatic import (
        DONE,
        WRITE,
        Multi,
        Program,
        admit,
        answer,
        configure,
        current,
        receipt,
    )

    runtime = Multi()
    program = Program(WRITE, DONE)
    with SQLiteStore(tmp_path / "source") as source:
        h = Harness(source, Host(Script()), runtime)
        ids = admit(h, program)
        assert (await h.engine.resume(*ids)).status == "suspended"
        approved = await answer(h, ids, current(h, ids), approved=True, arguments={"path": "b"})
        assert approved.status == "suspended"
        waiting = current(h, ids)
        assert waiting.status == "waiting_user" and waiting.interaction["approved"]
        data = manifest(source, ids[0])

    with SQLiteStore(tmp_path / "restored") as dest:
        dest.query.import_session_bundle(bundle(data))
        h = Harness(dest, Host(Script(reply())), runtime)
        configure(h, program)
        pending = current(h, ids)
        assert "approved" not in pending.interaction
        assert (await answer(h, ids, pending, kind="answer", value="second")).status == "suspended"
        local = current(h, ids)
        assert local.status == "waiting_approval" and local.arguments == {"path": "b"}
        assert len(runtime.invocations) == 1
        end = await answer(h, ids, local, approved=True)
        assert end.status == "completed" and end.checkpoint["tool_count"] == 1
        assert len(runtime.invocations) == 2
        assert runtime.invocations[-1][1] == {"kind": "answer", "value": "second"}
        assert not receipt(h, ids)[0]["is_error"]


def test_tool_calls_check_requires_started_at_for_running_and_unknown_outcome(store, sid):
    import sqlite3

    run = store.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
    for status in ("running", "unknown_outcome"):
        with pytest.raises(sqlite3.IntegrityError):
            store._db._conn.execute(
                "INSERT INTO tool_calls VALUES (?,?,?,?,?,?,?,?,?,?,NULL)",
                (sid, run.run_id, "b", f"c_{status}", 1, 0, "Read", "{}", status, None),
            )
