"""Portable execution facts and the v7 single-batch compatibility boundary."""

import io
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from unittest.mock import patch
from zipfile import ZipFile

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.kernel.errors import ConflictError, InvalidBundleError
from ouro.kernel.run import RunRecord
from ouro.kernel.session import ActiveMode, ModeMutation, QueuedInput, SessionMeta, SessionUiMeta
from ouro.kernel.tool import ToolCallRecord, ToolDefinition, ToolOutcomeRecord
from ouro.kernel.values import now
from tests.app.support import Harness, Host, Runtime, Script, reply
from tests.app.test_tool_submissions import ApproveB, request


def legacy_database(home):
    with SQLiteStore(home) as store:
        sid = store.ledger.create_session(SessionMeta(), SessionUiMeta()).meta.session_id
        run = store.ledger.start_run(
            sid,
            RunRecord(
                sid,
                0,
                checkpoint={
                    "driver": "turn",
                    "phase": "tools",
                    "tool_count": 3,
                },
            ),
            consumed_input_ids=(),
            messages=(),
        )
        call = ToolCallRecord("b", "old", 1, "Write", status="running", started_at=now())
        store.ledger.commit_tool_batch(
            sid,
            run,
            calls=(call,),
            outcomes=(ToolOutcomeRecord("b", "old", 1, {"error": "ambiguous"}, True),),
        )
        store.ledger.commit_tool_batch(
            sid, run.transition("suspended", suspend_reason="approval"), calls=(), outcomes=()
        )
    with closing(sqlite3.connect(home / "ouro.db")) as db, db:
        db.execute("PRAGMA user_version=7")
        db.execute("UPDATE tool_calls SET status='failed',interaction_json=NULL")
        binding = ToolDefinition("Write", "old").binding | {"batch_behavior": "compatible"}
        db.execute(
            "INSERT INTO tool_calls VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                sid,
                run.run_id,
                "b",
                "old",
                2,
                1,
                "Write",
                "{}",
                "waiting_approval",
                json.dumps({"binding": binding}),
            ),
        )
    return sid, run.run_id


async def test_v7_active_retry_and_legacy_wait_finish_without_resetting_counters(tmp_path):
    sid, rid = legacy_database(tmp_path)
    with SQLiteStore(tmp_path) as store:
        assert store._db._conn.execute("pragma user_version").fetchone()[0] == 8
        batch = store.query.get_active_tool_batch(sid, rid)
        first, wait = batch.calls
        assert first.status == "failed" and batch.outcomes[0].is_error and not first.host
        assert not wait.wait_id and wait.attempt == 2
        runtime = Runtime()
        host = Host(Script(reply()))
        host.tools["Write"] = ToolDefinition("Write", "current")
        h = Harness(store, host, runtime)
        done = await h.engine.resume(
            sid,
            rid,
            expected_call=wait,
            answers={"old": {"approved": True, "arguments": {"value": "edited"}}},
        )
        assert done.status == "completed", done.error
        assert done.checkpoint["tool_count"] == 5
        [(resumed, _)] = runtime.invocations
        assert resumed.attempt == 2 and resumed.arguments == {"value": "edited"}
        assert resumed.interaction["binding"] == host.tools["Write"].binding
        assert resumed.host["original_arguments"] == {}
        assert (
            len([m for m in store.query.list_messages(sid).messages if m.role == "tool_result"])
            == 1
        )
        assert store.query.run_result(sid, rid).had_tool_error


def test_v7_validation_failure_rolls_back_the_writer_version(tmp_path):
    legacy_database(tmp_path)
    with closing(sqlite3.connect(tmp_path / "ouro.db")) as db, db:
        db.execute("DELETE FROM tool_outcomes")
    with pytest.raises(ValueError, match="v7"):
        SQLiteStore(tmp_path)
    with closing(sqlite3.connect(tmp_path / "ouro.db")) as db:
        assert db.execute("pragma user_version").fetchone()[0] == 7
        assert db.execute("select count(*) from tool_calls").fetchone()[0] == 2


def manifest(store, sid):
    with store.query.export_session_bundle(sid) as stream, ZipFile(stream) as z:
        return json.loads(z.read("manifest.json"))


def bundle(data):
    stream = io.BytesIO()
    with ZipFile(stream, "w") as z:
        z.writestr("manifest.json", json.dumps(data))
    stream.seek(0)
    return stream


def test_old_archive_cannot_claim_host_semantics_and_reexports_ambiguous_failure(tmp_path):
    sid, rid = legacy_database(tmp_path / "v7")
    with SQLiteStore(tmp_path / "v7") as store:
        data = manifest(store, sid)
    data["version"] = 1
    rows = data["data"]["records"]
    rows["tool_calls"][0]["interaction_json"] = json.dumps(
        {"_host": {"version": 2, "submission_id": "injected", "error_code": "forged"}}
    )
    with SQLiteStore(tmp_path / "copy") as copy:
        copy.query.import_session_bundle(bundle(data))
        first = copy.query.get_active_tool_batch(sid, rid).calls[0]
        assert first.status == "failed" and not first.host
        current = manifest(copy, sid)
        assert current["version"] == 2
    with SQLiteStore(tmp_path / "again") as target:
        target.query.import_session_bundle(bundle(current))
        assert target.query.get_active_tool_batch(sid, rid).calls[0] == first
        assert target.query.run_result(sid, rid).had_tool_error
    rows["tool_calls"][0]["status"] = "completed"
    with SQLiteStore(tmp_path / "invalid") as target, pytest.raises(InvalidBundleError):
        target.query.import_session_bundle(bundle(data))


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
        assert view.outcomes == (observation,)
    bad = data["data"]["records"]["tool_calls"]
    next(row for row in bad if row["status"] == "failed")["interaction_json"] = "{}"
    with SQLiteStore(tmp_path / "bad") as dest, pytest.raises(InvalidBundleError):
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


async def test_suspended_exchange_validates_cursor_wait_and_receipt_prefix_on_import(tmp_path):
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
    with SQLiteStore(tmp_path / "reject") as copy:
        for corruption in (
            "cursor",
            "prefix",
            "wait",
            "active",
            "group",
            "effect",
            "missing_bindings",
        ):
            damaged = json.loads(json.dumps(data))
            tables = damaged["data"]["records"]
            row = tables["runs"][0]
            if corruption == "cursor":
                row["checkpoint_json"] = json.dumps(
                    json.loads(row["checkpoint_json"]) | {"next_index": 0}
                )
            elif corruption == "group":
                source = next(r for r in tables["messages"] if r["role"] == "assistant")
                blocks = json.loads(source["content_json"])
                del blocks[-1]["batch_id"]
                source["content_json"] = json.dumps(blocks)
            elif corruption == "missing_bindings":
                facts = json.loads(row["checkpoint_json"])
                del facts["submission"]["bindings"]
                row["checkpoint_json"] = json.dumps(facts)
            elif corruption == "effect":
                facts = json.loads(row["checkpoint_json"])
                facts["submission"]["bindings"]["C"]["effect"] = "unrecognized"
                row["checkpoint_json"] = json.dumps(facts)
            elif corruption == "prefix":
                tables["messages"].pop()
            elif corruption == "active":
                row["active_batch_id"] = None
            else:
                call = next(r for r in tables["tool_calls"] if r["status"] == "waiting_approval")
                details = json.loads(call["interaction_json"])
                del details["_host"]["wait_id"]
                call["interaction_json"] = json.dumps(details)
            with pytest.raises(InvalidBundleError):
                copy.query.import_session_bundle(bundle(damaged))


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
        assert not h.runtime.invocations


async def test_program_bundle_rebuilds_only_valid_pending_steps(tmp_path):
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
        assert (await h.engine.resume(*ids)).status == "suspended"
        waiting = current(h, ids)
        data = manifest(store, ids[0])
    with SQLiteStore(tmp_path / "good") as store:
        # Older projections may have charged different bytes. Replay enforces the current limit.
        row = data["data"]["records"]["runs"][0]
        facts = json.loads(row["checkpoint_json"])
        facts["program"]["exchange_bytes"] = 2 * 1024**2
        row["checkpoint_json"] = json.dumps(facts)
        with patch("ouro.kernel.program.project", side_effect=AssertionError):
            store.query.import_session_bundle(bundle(data))
        h = Harness(store, Host(Script(reply())), runtime)
        configure(h, program)
        end = await answer(h, ids, waiting, approved=True, arguments={"path": "b"})
        assert end.status == "completed", end.error
        assert not receipt(h, ids)[0]["is_error"]
        assert [c.arguments for c, _ in runtime.invocations] == [{}, {"path": "b"}]
        closed = manifest(store, ids[0])
    with SQLiteStore(tmp_path / "reject") as store:
        for corruption in (
            "parent_call_id",
            "settled_step",
            "exchange_bytes",
            "step",
            "exclusive",
            "bindings",
            "active",
            "parent",
            "source",
        ):
            damaged = json.loads(json.dumps(closed if corruption == "parent" else data))
            tables = damaged["data"]["records"]
            row = tables["runs"][0]
            if corruption == "parent":
                parent = next(r for r in tables["tool_calls"] if r["tool_call_id"] == "p")
                parent["tool_name"] = "Write"
            elif corruption == "source":
                source = next(r for r in tables["messages"] if r["role"] == "assistant")
                blocks = json.loads(source["content_json"])
                blocks[0]["arguments"]["code"] = ""
                source["content_json"] = json.dumps(blocks)
            elif corruption == "active":
                row["active_batch_id"] = None
            elif corruption in ("step", "exclusive"):
                child = next(r for r in tables["tool_calls"] if r["tool_name"] == "Read")
                interaction = json.loads(child["interaction_json"])
                interaction["_host"][corruption] = True
                child["interaction_json"] = json.dumps(interaction)
            else:
                facts = json.loads(row["checkpoint_json"])
                facts["program"][corruption] = {
                    "parent_call_id": "wrong",
                    "settled_step": 0,
                    "exchange_bytes": 0,
                    "bindings": {},
                }[corruption]
                row["checkpoint_json"] = json.dumps(facts)
            with pytest.raises(InvalidBundleError):
                store.query.import_session_bundle(bundle(damaged))
        store.query.import_session_bundle(bundle(closed))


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
