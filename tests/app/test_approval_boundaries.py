"""Regression tests for cross-boundary approval, delegation, task, and review-context invariants."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from ouro.adapters.plugins.bridge import PluginApprovalReviewer
from ouro.app.execution import reviewers as reviewers_mod
from ouro.app.execution.reviewers import (
    ReviewBatchCache,
    RuleApprovalReviewer,
    build_full_review_context,
    build_minimal_review_context,
)
from ouro.bootstrap import build_configuration, build_engine
from ouro.config.agents import AgentDefinitionsConfigManager
from ouro.config.permissions import PermissionConfigManager
from ouro.config.tool_execution import ToolExecutionConfigManager
from ouro.kernel.authorization import resolve_base_directory, resolve_file_scope
from ouro.kernel.delegation import AgentProfile, ToolSelection
from ouro.kernel.errors import ConfigError, ConflictError
from ouro.kernel.message import MessagePage, MessageRecord
from ouro.kernel.permissions import ReviewCall, ReviewContext, ReviewDecision
from ouro.kernel.ports.provider import StreamChunk
from ouro.kernel.session import (
    QueuedInput,
    SessionMeta,
    SessionModeState,
    SessionSnapshot,
    SessionState,
    SessionUiMeta,
)
from ouro.kernel.task import AgentTaskTarget, TaskSchedule
from ouro.kernel.tool import FileScope, ToolCallRecord, ToolDefinition
from ouro.kernel.values import now
from ouro.mcp.configuration import MCPConfigStore, MCPServerConfigUpdate
from ouro.mcp.models import MCPRemoteTool
from ouro.sdk import plugins as sdk
from ouro.transfer.service import DataTransferRequest, DataTransferService
from tests.app.support import Script
from tests.app.test_approval_architecture import (
    _builtin_reviewer,
    _install_plugin,
    _last_call,
    _receipts,
)
from tests.app.test_engine import call, reply
from tests.app.test_engine_extensions import session
from tests.mcp.test_manager import FakeFactory, FakeSession


async def test_legacy_mcp_permission_mode_denied_before_engine_starts_or_calls_server(
    tmp_path, monkeypatch
):
    server = FakeSession(tools=[MCPRemoteTool(name="read", annotations={"readOnlyHint": True})])
    factory = FakeFactory(server)
    monkeypatch.setattr("ouro.mcp.manager._default_client_factory", lambda: factory)

    home = tmp_path / "home"
    store = MCPConfigStore(home)
    store.config_path.parent.mkdir(parents=True, exist_ok=True)
    store.config_path.write_text(
        json.dumps(
            {
                "mcp": {
                    "servers": {
                        "old": {
                            "name": "Old",
                            "command": "fake",
                            "permission_mode": "deny",
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="permission_mode.*policy"):
        store.snapshot()

    with pytest.raises(ConfigError, match="permission_mode.*policy"):
        build_engine(home, providers={"default": lambda _: Script(reply("unused"))})

    # Rewriting another server entry cannot silently drop the legacy deny entry.
    with pytest.raises(ConfigError, match="permission_mode.*policy"):
        store.set_by_name("Other", MCPServerConfigUpdate(command="fake"))

    assert server.calls == []


_ASK_QUESTION = {
    "id": "q",
    "header": "Q",
    "question": "Pick one?",
    "options": [
        {"label": "A", "description": "Option A"},
        {"label": "B", "description": "Option B"},
    ],
}
_ASK_ANSWER = {"kind": "answer", "value": {"answers": {"q": ["A"]}}}


async def test_2a_reused_task_widened_session_allows_scheduled_and_generic_hook_continuations(
    tmp_path,
):
    cont_pkg = _install_plugin(
        tmp_path,
        "generic_cont",
        """import json
from ouro.sdk.plugins import Hook, PluginRegistration

def register(ctx):
    state = {"continued": False, "seen": []}

    async def on_finish(session, payload):
        state["seen"].append([session.approval_mode, session.unattended])
        (ctx.data_dir / "seen.json").write_text(json.dumps(state["seen"]), encoding="utf-8")
        if not state["continued"] and session.approval_mode == "full_auto":
            state["continued"] = True
            return {"next_input": {"text": "Generic hook continuation."}}
        return None

    return PluginRegistration(hooks=(Hook("on_run_finished", on_finish),))
""",
    )
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    due = now().replace(minute=0, second=0, microsecond=0)

    provider = Script(
        reply("occurrence 1 done"),
        [
            call("Write", {"path": "task2.txt", "content": "from-task2", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        reply("occurrence 2 done"),
        [
            call("Write", {"path": "cont.txt", "content": "from-cont", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        reply("continuation done"),
    )
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        await engine.plugins.configure("goal", enabled=False)
        task = engine.tasks.create(
            "Reusable task",
            TaskSchedule("hourly", due),
            AgentTaskTarget(
                "Run task.",
                str(ws),
                "default",
                approval_mode="ask",
                unattended=True,
                session_mode="reuse",
            ),
            at=due,
        )
        assert engine.tasks.dispatch_due(due) == 1
        first = await engine.serve_one()
        assert first.status == "completed", first.error
        sid = first.session_id
        assert engine.sessions.get(sid).meta.approval_mode == "ask"
        assert engine.sessions.get(sid).meta.unattended is True

        engine.plugins.install(cont_pkg, "generic_cont")
        await engine.plugins.configure("generic_cont", enabled=True)
        engine.sessions.update_meta(sid, {"approval_mode": "full_auto", "unattended": False})

        next_due = engine.tasks.store.get_task(task.task_id).next_run_at
        assert next_due is not None
        assert engine.tasks.dispatch_due(next_due) == 1
        second = await engine.serve_one()
        assert second.session_id == sid
        assert second.origin == "task"
        assert second.status == "completed", second.error

        cont = await engine.serve_one()
        assert cont.session_id == sid
        assert cont.origin == "plugin"
        assert cont.status == "completed", cont.error

        assert (ws / "task2.txt").read_text(encoding="utf-8") == "from-task2"
        assert (ws / "cont.txt").read_text(encoding="utf-8") == "from-cont"
        seen = json.loads(
            (home / "extensions" / "data" / "generic_cont" / "seen.json").read_text(
                encoding="utf-8"
            )
        )
        assert seen == [["full_auto", False], ["full_auto", False]]


async def test_2b_reused_task_tightened_session_blocks_scheduled_queued_and_async_delivery(
    tmp_path,
):
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    due = now().replace(minute=0, second=0, microsecond=0)

    provider = Script(
        [
            call("Write", {"path": "init.txt", "content": "ok", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        [
            call(
                "SpawnAgent",
                {"agent_id": "general", "execution_mode": "async", "task": "Background work."},
            ),
            StreamChunk("done"),
        ],
        reply("occurrence 1 done"),
        reply("async child done"),
        [
            call("Write", {"path": "from_async.txt", "content": "nope", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        reply("async delivery handled"),
        [
            call("Write", {"path": "from_queued.txt", "content": "nope", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        reply("queued task handled"),
        [
            call("Write", {"path": "from_next.txt", "content": "nope", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        reply("next task handled"),
    )
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        task = engine.tasks.create(
            "Full auto task",
            TaskSchedule("hourly", due),
            AgentTaskTarget(
                "Do work.",
                str(ws),
                "default",
                approval_mode="full_auto",
                unattended=False,
                session_mode="reuse",
            ),
            at=due,
        )
        assert engine.tasks.dispatch_due(due) == 1
        first = await engine.serve_one()
        assert first.status == "completed", first.error
        sid = first.session_id
        assert (ws / "init.txt").read_text(encoding="utf-8") == "ok"

        # Async child finishes and queues a delegation delivery while parent is still full_auto.
        child_run = await engine.serve_one()
        assert child_run.status == "completed", child_run.error
        queued = engine.sessions.query.list_queued_inputs(sid)
        assert len(queued) == 1 and queued[0].source == "delegation"

        # Tighten parent session AFTER delivery was queued and BEFORE dispatch.
        engine.sessions.update_meta(sid, {"approval_mode": "ask", "unattended": True})
        delivery_run = await engine.serve_one()
        assert delivery_run.session_id == sid
        assert delivery_run.origin == "delegation"
        assert delivery_run.status == "completed", delivery_run.error
        assert not (ws / "from_async.txt").exists()
        assert _last_call(engine, sid, delivery_run).host["error_code"] == (
            "approval_unattended_declined"
        )

        # Queue occurrence 2 while full_auto, then tighten to ask + unattended BEFORE dispatch.
        engine.sessions.update_meta(sid, {"approval_mode": "full_auto", "unattended": False})
        due2 = engine.tasks.store.get_task(task.task_id).next_run_at
        assert due2 is not None
        assert engine.tasks.dispatch_due(due2) == 1
        engine.sessions.update_meta(sid, {"approval_mode": "ask", "unattended": True})
        task2 = await engine.serve_one()
        assert task2.session_id == sid and task2.origin == "task"
        assert task2.status == "completed", task2.error
        assert not (ws / "from_queued.txt").exists()
        assert _last_call(engine, sid, task2).host["error_code"] == "approval_unattended_declined"

        # Occurrence 3 dispatched while already tightened also obeys ask + unattended.
        due3 = engine.tasks.store.get_task(task.task_id).next_run_at
        assert due3 is not None
        assert engine.tasks.dispatch_due(due3) == 1
        task3 = await engine.serve_one()
        assert task3.session_id == sid and task3.origin == "task"
        assert task3.status == "completed", task3.error
        assert not (ws / "from_next.txt").exists()
        assert _last_call(engine, sid, task3).host["error_code"] == "approval_unattended_declined"


async def test_2c_editing_task_initial_approval_only_affects_newly_created_sessions(tmp_path):
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    due = now().replace(minute=0, second=0, microsecond=0)

    provider = Script(
        reply("reuse 1"),
        [
            call("Write", {"path": "reuse_after_edit.txt", "content": "nope", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        reply("reuse 2"),
        [
            call("Write", {"path": "new1.txt", "content": "nope", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        reply("new 1"),
        [
            call("Write", {"path": "new2.txt", "content": "allowed", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        reply("new 2"),
    )
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        reuse_task = engine.tasks.create(
            "Reuse task",
            TaskSchedule("hourly", due),
            AgentTaskTarget(
                "Reuse prompt.",
                str(ws),
                "default",
                approval_mode="ask",
                unattended=True,
                session_mode="reuse",
            ),
            at=due,
        )
        assert engine.tasks.dispatch_due(due) == 1
        r1 = await engine.serve_one()
        assert r1.status == "completed", r1.error
        sid_reuse = r1.session_id

        # Edit only approval_mode and unattended while keeping workspace unchanged.
        latest_reuse = engine.tasks.store.get_task(reuse_task.task_id)
        updated_reuse = engine.tasks.save(
            replace(
                latest_reuse,
                target=replace(latest_reuse.target, approval_mode="full_auto", unattended=False),
            ),
            at=latest_reuse.next_run_at,
        )
        assert updated_reuse.next_run_at is not None
        assert engine.tasks.dispatch_due(updated_reuse.next_run_at) == 1
        r2 = await engine.serve_one()
        assert r2.status == "completed", r2.error
        assert r2.session_id == sid_reuse
        assert engine.sessions.get(sid_reuse).meta.approval_mode == "ask"
        assert engine.sessions.get(sid_reuse).meta.unattended is True
        assert not (ws / "reuse_after_edit.txt").exists()
        assert _last_call(engine, sid_reuse, r2).host["error_code"] == (
            "approval_unattended_declined"
        )

        # Pause reuse task so only the session_mode="new" task dispatches next.
        latest_after = engine.tasks.store.get_task(reuse_task.task_id)
        engine.tasks.save(replace(latest_after, enabled=False))

        new_task = engine.tasks.create(
            "New session task",
            TaskSchedule("hourly", due),
            AgentTaskTarget(
                "New prompt.",
                str(ws),
                "default",
                approval_mode="ask",
                unattended=True,
                session_mode="new",
            ),
            at=due,
        )
        assert engine.tasks.dispatch_due(due) == 1
        n1 = await engine.serve_one()
        assert n1.status == "completed", n1.error
        sid_new1 = n1.session_id
        assert not (ws / "new1.txt").exists()

        latest_new = engine.tasks.store.get_task(new_task.task_id)
        updated_new = engine.tasks.save(
            replace(
                latest_new,
                target=replace(latest_new.target, approval_mode="full_auto", unattended=False),
            ),
            at=latest_new.next_run_at,
        )
        assert updated_new.next_run_at is not None
        assert engine.tasks.dispatch_due(updated_new.next_run_at) == 1
        n2 = await engine.serve_one()
        assert n2.status == "completed", n2.error
        sid_new2 = n2.session_id
        assert sid_new2 != sid_new1
        assert (ws / "new2.txt").read_text(encoding="utf-8") == "allowed"
        assert engine.sessions.get(sid_new2).meta.approval_mode == "full_auto"
        assert engine.sessions.get(sid_new2).meta.unattended is False
        assert engine.sessions.get(sid_new1).meta.approval_mode == "ask"
        assert engine.sessions.get(sid_new1).meta.unattended is True


async def test_2d_task_session_restart_and_archive_import_follow_saved_session_without_tasks_table(
    tmp_path,
):
    src_home, dst_home = tmp_path / "src_home", tmp_path / "dst_home"
    ws = tmp_path / "ws"
    ws.mkdir()
    due = now().replace(minute=0, second=0, microsecond=0)

    provider_init = Script(
        [
            call("Write", {"path": "wait.txt", "content": "approved", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
    )
    async with build_engine(src_home, providers={"default": lambda _: provider_init}) as engine:
        engine.tasks.create(
            "Review interactive task",
            TaskSchedule("hourly", due),
            AgentTaskTarget(
                "Review task.",
                str(ws),
                "default",
                approval_mode="review",
                unattended=False,
                session_mode="new",
            ),
            at=due,
        )
        assert engine.tasks.dispatch_due(due) == 1
        waiting = await engine.serve_one()
        assert waiting.suspend_reason == "approval"
        sid = waiting.session_id
        run_id = waiting.run_id

    archive = tmp_path / "task-review.zip"
    DataTransferService(src_home).transfer(
        DataTransferRequest(action="export", kind="sessions", path=archive, identities=(sid,))
    )
    DataTransferService(dst_home).transfer(
        DataTransferRequest(action="import", kind="sessions", path=archive)
    )

    for label, target_home in (("restart", src_home), ("import", dst_home)):
        for name in ("wait.txt", f"additive_{label}.txt", f"escalate_{label}.txt"):
            (ws / name).unlink(missing_ok=True)
        provider_next = Script(
            [
                call(
                    "Write",
                    {"path": f"additive_{label}.txt", "content": "ok", "mode": "create"},
                ),
                StreamChunk("done"),
            ],
            [
                call(
                    "Write",
                    {"path": f"escalate_{label}.txt", "content": "ask", "mode": "overwrite"},
                ),
                StreamChunk("done"),
            ],
            reply("all done"),
        )
        async with build_engine(
            target_home, providers={"default": lambda _, p=provider_next: p}
        ) as engine:
            if label == "import":
                assert not engine.tasks.store.list_tasks()
            [pending] = engine.sessions.query.get_active_tool_batch(sid, run_id).calls
            assert "approved" not in (pending.interaction or {})
            assert "granted" not in (pending.interaction or {})

            # Existing wait still requires a valid wait_id answer.
            with pytest.raises(ConflictError):
                await engine.answer_call(
                    sid,
                    run_id,
                    pending.batch_id,
                    pending.tool_call_id,
                    pending.attempt,
                    {"approved": True},
                    wait_id="wrong-wait-id",
                )

            # Approving finishes the waited overwrite, auto-approves additive create under review,
            # and escalates the subsequent overwrite to a fresh approval wait.
            next_wait = await engine.answer_call(
                sid,
                run_id,
                pending.batch_id,
                pending.tool_call_id,
                pending.attempt,
                {"approved": True},
                wait_id=pending.wait_id,
            )
            assert next_wait.suspend_reason == "approval"
            assert (ws / "wait.txt").read_text(encoding="utf-8") == "approved"
            assert (ws / f"additive_{label}.txt").read_text(encoding="utf-8") == "ok"
            assert not (ws / f"escalate_{label}.txt").exists()


async def test_3a_subagent_one_time_inherit_snapshots_parent_at_creation(tmp_path):
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()

    provider = Script(
        [
            call(
                "SpawnAgent",
                {"agent_id": "general", "execution_mode": "async", "task": "Child A task."},
            ),
            StreamChunk("done"),
        ],
        reply("Spawned A."),
        # Child A runs AFTER parent switched to ask + unattended, yet keeps full_auto + interactive.
        [
            call("Write", {"path": "a.txt", "content": "from-a", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        [call("AskUser", {"questions": [_ASK_QUESTION]}), StreamChunk("done")],
        # Parent (now ask + unattended) spawns Child B.
        [
            call(
                "SpawnAgent",
                {"agent_id": "general", "execution_mode": "async", "task": "Child B task."},
            ),
            StreamChunk("done"),
        ],
        reply("Spawned B."),
        # Child B runs under its creation-time ask + unattended settings.
        [
            call("Write", {"path": "b.txt", "content": "nope", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        [call("AskUser", {"questions": [_ASK_QUESTION]}), StreamChunk("done")],
        reply("Child B done."),
        reply("Parent handled B."),
        # Resuming Child A after answering AskUser continues under full_auto.
        [
            call("Write", {"path": "a2.txt", "content": "from-a2", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        reply("Child A done."),
        reply("Parent handled A."),
    )
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        sid = await session(
            engine,
            "Spawn A.",
            workspace=str(ws),
            approval_mode="full_auto",
            unattended=False,
        )
        run_a = await engine.serve_one()
        assert run_a.status == "completed", run_a.error
        [link_a] = engine.agents.relations.list_delegations(sid)
        assert link_a.child_session_id is not None
        meta_a = engine.sessions.get(link_a.child_session_id).meta
        assert (meta_a.approval_mode, meta_a.unattended) == ("full_auto", False)

        # Change parent to ask + unattended BEFORE Child A even executes and before spawning B.
        engine.sessions.update_meta(sid, {"approval_mode": "ask", "unattended": True})

        # Child A keeps full_auto + interactive: auto-writes a.txt and suspends on AskUser.
        ran_a_wait = await engine.serve_one()
        assert ran_a_wait.session_id == link_a.child_session_id
        assert ran_a_wait.suspend_reason == "user_input"
        assert (ws / "a.txt").read_text(encoding="utf-8") == "from-a"

        # Now parent (ask + unattended) spawns Child B using the same inherit profile.
        await engine.sessions.enqueue(sid, QueuedInput({"text": "Spawn B."}))
        spawn_b = await engine.serve_one()
        assert spawn_b.session_id == sid and spawn_b.status == "completed", spawn_b.error

        links = engine.agents.relations.list_delegations(sid)
        link_b = next(item for item in links if item.delegation_id != link_a.delegation_id)
        assert link_b.child_session_id is not None
        meta_b = engine.sessions.get(link_b.child_session_id).meta
        assert (meta_b.approval_mode, meta_b.unattended) == ("ask", True)

        # Child B declines write and receives unattended guidance for AskUser without suspending.
        ran_b = await engine.serve_one()
        assert ran_b.session_id == link_b.child_session_id
        assert ran_b.status == "completed", ran_b.error
        assert not (ws / "b.txt").exists()
        b_receipts = _receipts(engine, link_b.child_session_id)
        assert "Unattended mode is active" in b_receipts[0]["result"]["error"]
        assert b_receipts[1]["is_error"] is False
        assert "unattended" in b_receipts[1]["result"]["content"].lower()
        assert (await engine.serve_one()).session_id == sid

        # Child A still retains full_auto + interactive and finishes cleanly after AskUser answer.
        [pending_a] = engine.sessions.query.get_active_tool_batch(
            link_a.child_session_id, ran_a_wait.run_id
        ).calls
        done_a = await engine.answer_call(
            link_a.child_session_id,
            ran_a_wait.run_id,
            pending_a.batch_id,
            pending_a.tool_call_id,
            pending_a.attempt,
            _ASK_ANSWER,
            wait_id=pending_a.wait_id,
        )
        assert done_a.status == "completed", done_a.error
        assert (ws / "a2.txt").read_text(encoding="utf-8") == "from-a2"
        final_meta_a = engine.sessions.get(link_a.child_session_id).meta
        assert (final_meta_a.approval_mode, final_meta_a.unattended) == ("full_auto", False)


async def test_3b_subagent_fixed_config_overrides_parent_across_sync_async_and_host(tmp_path):
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()

    mgr = AgentDefinitionsConfigManager(home)
    mgr.create(
        AgentProfile(
            agent_id="auto_interactive",
            name="Auto Interactive",
            description="Fixed full_auto interactive child.",
            system_prompt="Write and ask.",
            approval_mode="full_auto",
            unattended=False,
        )
    )
    mgr.create(
        AgentProfile(
            agent_id="ask_unattended",
            name="Ask Unattended",
            description="Fixed ask unattended child.",
            system_prompt="Try write and ask.",
            approval_mode="ask",
            unattended=True,
        )
    )

    # Direction 1: parent is ask + unattended; fixed child is full_auto + interactive.
    provider1 = Script(
        # sync spawn
        [
            call(
                "SpawnAgent",
                {"agent_id": "auto_interactive", "execution_mode": "sync", "task": "Sync work."},
            ),
            StreamChunk("done"),
        ],
        [
            call("Write", {"path": "d1_sync.txt", "content": "ok", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        [call("AskUser", {"questions": [_ASK_QUESTION]}), StreamChunk("done")],
        reply("sync child done"),
        reply("parent sync done"),
        # async spawn
        [
            call(
                "SpawnAgent",
                {"agent_id": "auto_interactive", "execution_mode": "async", "task": "Async work."},
            ),
            StreamChunk("done"),
        ],
        reply("parent async done"),
        [
            call("Write", {"path": "d1_async.txt", "content": "ok", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        [call("AskUser", {"questions": [_ASK_QUESTION]}), StreamChunk("done")],
        reply("async child done"),
        reply("parent received async"),
        # host spawn
        [
            call("Write", {"path": "d1_host.txt", "content": "ok", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        [call("AskUser", {"questions": [_ASK_QUESTION]}), StreamChunk("done")],
        reply("host child done"),
        reply("parent received host"),
    )
    async with build_engine(home, providers={"default": lambda _: provider1}) as engine:
        parent_id = await session(
            engine, "Sync spawn.", workspace=str(ws), approval_mode="ask", unattended=True
        )
        # 1) sync
        p_sync_wait = await engine.serve_one()
        assert p_sync_wait.suspend_reason == "child_wait"
        c_sync_wait = await engine.serve_one()
        assert c_sync_wait.suspend_reason == "user_input"
        assert (ws / "d1_sync.txt").read_text(encoding="utf-8") == "ok"
        c_sync_meta = engine.sessions.get(c_sync_wait.session_id).meta
        assert (c_sync_meta.approval_mode, c_sync_meta.unattended) == ("full_auto", False)
        [pending_sync] = engine.sessions.query.get_active_tool_batch(
            c_sync_wait.session_id, c_sync_wait.run_id
        ).calls
        c_sync_done = await engine.answer_call(
            c_sync_wait.session_id,
            c_sync_wait.run_id,
            pending_sync.batch_id,
            pending_sync.tool_call_id,
            pending_sync.attempt,
            _ASK_ANSWER,
            wait_id=pending_sync.wait_id,
        )
        assert c_sync_done.status == "completed", c_sync_done.error
        assert engine.sessions.query.get_run(parent_id, p_sync_wait.run_id).status == "completed"

        # 2) async
        await engine.sessions.enqueue(parent_id, QueuedInput({"text": "Async spawn."}))
        p_async = await engine.serve_one()
        assert p_async.status == "completed", p_async.error
        c_async_wait = await engine.serve_one()
        assert c_async_wait.suspend_reason == "user_input"
        assert (ws / "d1_async.txt").read_text(encoding="utf-8") == "ok"
        c_async_meta = engine.sessions.get(c_async_wait.session_id).meta
        assert (c_async_meta.approval_mode, c_async_meta.unattended) == ("full_auto", False)
        [pending_async] = engine.sessions.query.get_active_tool_batch(
            c_async_wait.session_id, c_async_wait.run_id
        ).calls
        c_async_done = await engine.answer_call(
            c_async_wait.session_id,
            c_async_wait.run_id,
            pending_async.batch_id,
            pending_async.tool_call_id,
            pending_async.attempt,
            _ASK_ANSWER,
            wait_id=pending_async.wait_id,
        )
        assert c_async_done.status == "completed", c_async_done.error
        p_recv_async = await engine.serve_one()
        assert p_recv_async.session_id == parent_id and p_recv_async.status == "completed"

        # 3) host spawn (must NOT force unattended=True)
        with closing(engine.plugins.host.snapshot()) as catalog:
            host_link = engine.agents.spawn_host(
                parent_id,
                p_async.run_id,
                "host-fixed-1",
                {"agent_id": "auto_interactive", "task": "Host work.", "execution_mode": "async"},
                catalog.tools,
            )
        assert host_link.child_session_id is not None
        c_host_meta = engine.sessions.get(host_link.child_session_id).meta
        assert (c_host_meta.approval_mode, c_host_meta.unattended) == ("full_auto", False)
        c_host_wait = await engine.serve_one()
        assert c_host_wait.session_id == host_link.child_session_id
        assert c_host_wait.suspend_reason == "user_input"
        assert (ws / "d1_host.txt").read_text(encoding="utf-8") == "ok"
        [pending_host] = engine.sessions.query.get_active_tool_batch(
            c_host_wait.session_id, c_host_wait.run_id
        ).calls
        c_host_done = await engine.answer_call(
            c_host_wait.session_id,
            c_host_wait.run_id,
            pending_host.batch_id,
            pending_host.tool_call_id,
            pending_host.attempt,
            _ASK_ANSWER,
            wait_id=pending_host.wait_id,
        )
        assert c_host_done.status == "completed", c_host_done.error
        p_recv_host = await engine.serve_one()
        assert p_recv_host.session_id == parent_id and p_recv_host.status == "completed"

    # Direction 2: parent is full_auto + interactive; fixed child is ask + unattended.
    provider2 = Script(
        # sync spawn
        [
            call(
                "SpawnAgent",
                {"agent_id": "ask_unattended", "execution_mode": "sync", "task": "Sync narrow."},
            ),
            StreamChunk("done"),
        ],
        [
            call("Write", {"path": "d2_sync.txt", "content": "nope", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        [call("AskUser", {"questions": [_ASK_QUESTION]}), StreamChunk("done")],
        reply("sync narrow done"),
        reply("parent sync narrow done"),
        # async spawn
        [
            call(
                "SpawnAgent",
                {"agent_id": "ask_unattended", "execution_mode": "async", "task": "Async narrow."},
            ),
            StreamChunk("done"),
        ],
        reply("parent async narrow done"),
        [
            call("Write", {"path": "d2_async.txt", "content": "nope", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        [call("AskUser", {"questions": [_ASK_QUESTION]}), StreamChunk("done")],
        reply("async narrow done"),
        reply("parent recv async narrow"),
        # host spawn
        [
            call("Write", {"path": "d2_host.txt", "content": "nope", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        [call("AskUser", {"questions": [_ASK_QUESTION]}), StreamChunk("done")],
        reply("host narrow done"),
        reply("parent recv host narrow"),
    )
    async with build_engine(home, providers={"default": lambda _: provider2}) as engine:
        parent_id = await session(
            engine, "Sync narrow.", workspace=str(ws), approval_mode="full_auto", unattended=False
        )
        # 1) sync
        p_sync_wait = await engine.serve_one()
        assert p_sync_wait.suspend_reason == "child_wait"
        c_sync = await engine.serve_one()
        assert c_sync.status == "completed", c_sync.error
        assert not (ws / "d2_sync.txt").exists()
        assert (
            engine.sessions.get(c_sync.session_id).meta.approval_mode,
            engine.sessions.get(c_sync.session_id).meta.unattended,
        ) == ("ask", True)
        r_sync = _receipts(engine, c_sync.session_id)
        assert "Unattended mode is active" in r_sync[0]["result"]["error"]
        assert "unattended" in r_sync[1]["result"]["content"].lower()

        # 2) async
        await engine.sessions.enqueue(parent_id, QueuedInput({"text": "Async narrow."}))
        p_async = await engine.serve_one()
        assert p_async.status == "completed", p_async.error
        c_async = await engine.serve_one()
        assert c_async.status == "completed", c_async.error
        assert not (ws / "d2_async.txt").exists()
        assert (
            engine.sessions.get(c_async.session_id).meta.approval_mode,
            engine.sessions.get(c_async.session_id).meta.unattended,
        ) == ("ask", True)
        r_async = _receipts(engine, c_async.session_id)
        assert "Unattended mode is active" in r_async[0]["result"]["error"]
        assert "unattended" in r_async[1]["result"]["content"].lower()
        assert (await engine.serve_one()).session_id == parent_id

        # 3) host spawn
        with closing(engine.plugins.host.snapshot()) as catalog:
            host_link = engine.agents.spawn_host(
                parent_id,
                p_async.run_id,
                "host-fixed-2",
                {"agent_id": "ask_unattended", "task": "Host narrow.", "execution_mode": "async"},
                catalog.tools,
            )
        c_host = await engine.serve_one()
        assert c_host.session_id == host_link.child_session_id
        assert c_host.status == "completed", c_host.error
        assert not (ws / "d2_host.txt").exists()
        assert (
            engine.sessions.get(c_host.session_id).meta.approval_mode,
            engine.sessions.get(c_host.session_id).meta.unattended,
        ) == ("ask", True)
        r_host = _receipts(engine, c_host.session_id)
        assert "Unattended mode is active" in r_host[0]["result"]["error"]
        assert "unattended" in r_host[1]["result"]["content"].lower()


async def test_3c_parent_child_messages_deliver_independently_without_altering_permissions(
    tmp_path,
):
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    AgentDefinitionsConfigManager(home).create(
        AgentProfile(
            agent_id="ask_child",
            name="Ask Child",
            description="Fixed ask unattended child.",
            system_prompt="Try write.",
            approval_mode="ask",
            unattended=True,
        )
    )

    provider = Script(
        [
            call(
                "SpawnAgent",
                {"agent_id": "general", "execution_mode": "sync", "task": "Initial."},
            ),
            StreamChunk("done"),
        ],
        reply("Child initial done."),
        reply("Parent initial done."),
    )
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        sid = await session(
            engine, "Start full_auto.", workspace=str(ws), approval_mode="full_auto"
        )
        wait_run = await engine.serve_one()
        assert wait_run.suspend_reason == "child_wait"
        child_initial = await engine.serve_one()
        assert child_initial.status == "completed", child_initial.error
        [link] = engine.agents.relations.list_delegations(sid)
        assert link.child_session_id is not None

        # Tighten parent to ask + unattended; send both follow_up and steer to full_auto child.
        engine.sessions.update_meta(sid, {"approval_mode": "ask", "unattended": True})
        for mode in ("follow_up", "steer"):
            provider.rounds.extend(
                [
                    [
                        call(
                            "SendAgentMessage",
                            {
                                "delegation_id": link.delegation_id,
                                "message": f"Write via {mode}.",
                                "mode": mode,
                            },
                        ),
                        StreamChunk("done"),
                    ],
                    reply(f"Sent {mode}."),
                    [
                        call(
                            "Write",
                            {
                                "path": f"child_{mode}.txt",
                                "content": f"child-{mode}",
                                "mode": "overwrite",
                            },
                        ),
                        StreamChunk("done"),
                    ],
                    reply(f"Child finished {mode}."),
                    [
                        call(
                            "Write",
                            {
                                "path": f"parent_after_{mode}.txt",
                                "content": "nope",
                                "mode": "overwrite",
                            },
                        ),
                        StreamChunk("done"),
                    ],
                    reply(f"Parent handled {mode} result."),
                ]
            )
            await engine.sessions.enqueue(sid, QueuedInput({"text": f"Trigger {mode}."}))
            send_run = await engine.serve_one()
            assert send_run.session_id == sid and send_run.status == "completed", send_run.error
            assert _receipts(engine, sid)[-1]["is_error"] is False

            child_run = await engine.serve_one()
            assert child_run.session_id == link.child_session_id
            assert child_run.status == "completed", child_run.error
            assert (ws / f"child_{mode}.txt").read_text(encoding="utf-8") == f"child-{mode}"

            parent_delivery = await engine.serve_one()
            assert parent_delivery.session_id == sid
            assert parent_delivery.origin == "delegation"
            assert parent_delivery.status == "completed", parent_delivery.error
            assert not (ws / f"parent_after_{mode}.txt").exists()
            assert _last_call(engine, sid, parent_delivery).host["error_code"] == (
                "approval_unattended_declined"
            )

            # Neither session's settings changed.
            p_meta = engine.sessions.get(sid).meta
            c_meta = engine.sessions.get(link.child_session_id).meta
            assert (p_meta.approval_mode, p_meta.unattended) == ("ask", True)
            assert (c_meta.approval_mode, c_meta.unattended) == ("full_auto", False)

        # Reverse direction: full_auto parent cannot authorize ask + unattended child's write.
        engine.sessions.update_meta(sid, {"approval_mode": "full_auto", "unattended": False})
        provider.rounds.extend(
            [
                [
                    call(
                        "SpawnAgent",
                        {"agent_id": "ask_child", "execution_mode": "sync", "task": "Ready."},
                    ),
                    StreamChunk("done"),
                ],
                reply("Ask child ready."),
                reply("Parent spawned ask child."),
            ]
        )
        await engine.sessions.enqueue(sid, QueuedInput({"text": "Spawn ask child."}))
        assert (await engine.serve_one()).suspend_reason == "child_wait"
        assert (await engine.serve_one()).status == "completed"
        ask_link = next(
            item
            for item in engine.agents.relations.list_delegations(sid)
            if item.delegation_id != link.delegation_id
        )
        assert ask_link.child_session_id is not None

        provider.rounds.extend(
            [
                [
                    call(
                        "SendAgentMessage",
                        {
                            "delegation_id": ask_link.delegation_id,
                            "message": "Try writing.",
                            "mode": "follow_up",
                        },
                    ),
                    StreamChunk("done"),
                ],
                reply("Sent to ask child."),
                [
                    call(
                        "Write",
                        {"path": "ask_child_write.txt", "content": "nope", "mode": "overwrite"},
                    ),
                    StreamChunk("done"),
                ],
                reply("Ask child declined."),
                reply("Parent noted."),
            ]
        )
        await engine.sessions.enqueue(sid, QueuedInput({"text": "Tell ask child to write."}))
        assert (await engine.serve_one()).status == "completed"
        ask_child_run = await engine.serve_one()
        assert ask_child_run.session_id == ask_link.child_session_id
        assert ask_child_run.status == "completed", ask_child_run.error
        assert not (ws / "ask_child_write.txt").exists()
        assert _last_call(engine, ask_link.child_session_id, ask_child_run).host["error_code"] == (
            "approval_unattended_declined"
        )


async def test_3d_subagent_profile_edits_restart_idempotent_retry_and_meta_immutability(
    tmp_path,
):
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    mgr = AgentDefinitionsConfigManager(home)
    mgr.create(
        AgentProfile(
            agent_id="pin_worker",
            name="Pin Worker",
            description="Worker whose profile will change.",
            system_prompt="Write files.",
            approval_mode="full_auto",
            unattended=False,
        )
    )

    provider1 = Script(
        reply("parent ready"),
        [
            call("Write", {"path": "a1.txt", "content": "a1", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        reply("child A done 1"),
        reply("parent got A1"),
    )
    async with build_engine(home, providers={"default": lambda _: provider1}) as engine:
        parent_id = await session(
            engine, "Init.", workspace=str(ws), approval_mode="ask", unattended=True
        )
        parent_run = await engine.serve_one()
        assert parent_run.status == "completed", parent_run.error

        with closing(engine.plugins.host.snapshot()) as catalog:
            link_a = engine.agents.spawn_host(
                parent_id,
                parent_run.run_id,
                "idemp-a",
                {"agent_id": "pin_worker", "task": "Run A.", "execution_mode": "async"},
                catalog.tools,
            )
        assert link_a.child_session_id is not None
        child_a_id = link_a.child_session_id
        assert (await engine.serve_one()).session_id == child_a_id
        assert (await engine.serve_one()).session_id == parent_id
        assert (ws / "a1.txt").read_text(encoding="utf-8") == "a1"

    # Edit profile to ask + unattended, then restart engine and recover.
    mgr.update(
        AgentProfile(
            agent_id="pin_worker",
            name="Pin Worker",
            description="Worker whose profile changed.",
            system_prompt="Write files.",
            approval_mode="ask",
            unattended=True,
        )
    )

    provider2 = Script(
        [
            call("Write", {"path": "a2.txt", "content": "a2", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        reply("child A done 2"),
        reply("parent got A2"),
        [
            call("Write", {"path": "b1.txt", "content": "nope", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        reply("child B declined"),
        reply("parent got B1"),
    )
    async with build_engine(home, providers={"default": lambda _: provider2}) as engine:
        await engine.recovery.recover()

        # Child A retains its creation-time full_auto + interactive after profile edit & restart.
        meta_a = engine.sessions.get(child_a_id).meta
        assert (meta_a.approval_mode, meta_a.unattended) == ("full_auto", False)

        # Idempotent retry of the same spawn request returns child A with original authority.
        with closing(engine.plugins.host.snapshot()) as catalog:
            retried = engine.agents.spawn_host(
                parent_id,
                parent_run.run_id,
                "idemp-a",
                {"agent_id": "pin_worker", "task": "Run A.", "execution_mode": "async"},
                catalog.tools,
            )
        assert retried.delegation_id == link_a.delegation_id
        assert (retried.authority.approval_mode, retried.authority.unattended) == (
            "full_auto",
            False,
        )

        # Direct metadata mutation of subagent approval_mode or unattended is rejected.
        with pytest.raises(ConflictError, match="fixed at creation"):
            engine.sessions.update_meta(child_a_id, {"approval_mode": "ask"})
        with pytest.raises(ConflictError, match="fixed at creation"):
            engine.sessions.update_meta(child_a_id, {"unattended": True})
        assert (
            engine.sessions.get(child_a_id).meta.approval_mode,
            engine.sessions.get(child_a_id).meta.unattended,
        ) == ("full_auto", False)

        # Child A still writes under its original full_auto after restart.
        engine.agents.send(
            parent_id, link_a.delegation_id, "Write a2.", steer=False, input_id="a-follow"
        )
        run_a2 = await engine.serve_one()
        assert run_a2.session_id == child_a_id and run_a2.status == "completed", run_a2.error
        assert (ws / "a2.txt").read_text(encoding="utf-8") == "a2"
        assert (await engine.serve_one()).session_id == parent_id

        # New child B picks up the updated profile config (ask + unattended).
        with closing(engine.plugins.host.snapshot()) as catalog:
            link_b = engine.agents.spawn_host(
                parent_id,
                parent_run.run_id,
                "idemp-b",
                {"agent_id": "pin_worker", "task": "Run B.", "execution_mode": "async"},
                catalog.tools,
            )
        assert link_b.child_session_id is not None
        meta_b = engine.sessions.get(link_b.child_session_id).meta
        assert (meta_b.approval_mode, meta_b.unattended) == ("ask", True)
        run_b = await engine.serve_one()
        assert run_b.session_id == link_b.child_session_id and run_b.status == "completed"
        assert not (ws / "b1.txt").exists()
        assert _last_call(engine, link_b.child_session_id, run_b).host["error_code"] == (
            "approval_unattended_declined"
        )


async def test_3e_subagent_independent_constraints_send_handles_readonly_and_deny(
    tmp_path,
):
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    mgr = AgentDefinitionsConfigManager(home)
    mgr.create(
        AgentProfile(
            agent_id="ro_auto",
            name="Read Only Auto",
            description="Fixed full_auto with Read only.",
            system_prompt="Read only.",
            tool_selection=ToolSelection(mode="selected", names=("Read",)),
            approval_mode="full_auto",
            unattended=True,
        )
    )
    mgr.create(
        AgentProfile(
            agent_id="write_auto",
            name="Write Auto",
            description="Fixed full_auto with all tools.",
            system_prompt="Write files.",
            approval_mode="full_auto",
            unattended=True,
        )
    )

    provider = Script(
        [
            call(
                "SpawnAgent",
                {"agent_id": "write_auto", "execution_mode": "sync", "task": "Ready."},
            ),
            StreamChunk("done"),
        ],
        reply("Write child ready."),
        reply("Parent 1 ready."),
        # Other root session creates its own delegation so parent 1 has an unowned handle.
        [
            call(
                "SpawnAgent",
                {"agent_id": "write_auto", "execution_mode": "sync", "task": "Other ready."},
            ),
            StreamChunk("done"),
        ],
        reply("Other child ready."),
        reply("Parent 2 ready."),
    )
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        sid1 = await session(engine, "Parent 1.", workspace=str(ws), approval_mode="full_auto")
        assert (await engine.serve_one()).suspend_reason == "child_wait"
        assert (await engine.serve_one()).status == "completed"
        [link1] = engine.agents.relations.list_delegations(sid1)
        assert link1.child_session_id is not None

        sid2 = await session(engine, "Parent 2.", workspace=str(ws), approval_mode="full_auto")
        assert (await engine.serve_one()).suspend_reason == "child_wait"
        assert (await engine.serve_one()).status == "completed"
        [link2] = engine.agents.relations.list_delegations(sid2)
        assert link2.child_session_id is not None

        # 1) Explicit deny on SendAgentMessage blocks delivery.
        PermissionConfigManager(home).set_tool_policy("ouro.host/tools/SendAgentMessage", "deny")
        provider.rounds.extend(
            [
                [
                    call(
                        "SendAgentMessage",
                        {
                            "delegation_id": link1.delegation_id,
                            "message": "Denied.",
                            "mode": "follow_up",
                        },
                    ),
                    StreamChunk("done"),
                ],
                reply("Send denied."),
            ]
        )
        await engine.sessions.enqueue(sid1, QueuedInput({"text": "Try denied send."}))
        deny_send_run = await engine.serve_one()
        assert deny_send_run.status == "completed", deny_send_run.error
        assert _last_call(engine, sid1, deny_send_run).host["error_code"] == "permission_denied"
        assert not engine.sessions.query.list_queued_inputs(link1.child_session_id)
        PermissionConfigManager(home).clear_tool_policy("ouro.host/tools/SendAgentMessage")

        # 2) Unknown, unowned, and closed handles do not deliver.
        engine.agents.close(sid1, link1.delegation_id)
        for bad_handle in ("dlg_does_not_exist", link2.delegation_id, link1.delegation_id):
            provider.rounds.extend(
                [
                    [
                        call(
                            "SendAgentMessage",
                            {
                                "delegation_id": bad_handle,
                                "message": "Should fail.",
                                "mode": "follow_up",
                            },
                        ),
                        StreamChunk("done"),
                    ],
                    reply("Bad handle failed."),
                ]
            )
            await engine.sessions.enqueue(sid1, QueuedInput({"text": f"Bad {bad_handle}."}))
            bad_run = await engine.serve_one()
            assert bad_run.status == "completed", bad_run.error
            assert _receipts(engine, sid1)[-1]["is_error"] is True
        assert not engine.sessions.query.list_queued_inputs(link1.child_session_id)
        assert not engine.sessions.query.list_queued_inputs(link2.child_session_id)

        # 3) Read-only child (selected Read only) keeps Write blocked even with full_auto + msg.
        provider.rounds.extend(
            [
                [
                    call(
                        "SpawnAgent",
                        {"agent_id": "ro_auto", "execution_mode": "sync", "task": "Read."},
                    ),
                    StreamChunk("done"),
                ],
                reply("RO ready."),
                reply("Parent spawned RO."),
                [
                    call(
                        "SendAgentMessage",
                        {
                            "delegation_id": "__PLACEHOLDER__",
                            "message": "Try Write anyway.",
                            "mode": "follow_up",
                        },
                    ),
                    StreamChunk("done"),
                ],
            ]
        )
        # Pop the placeholder round until we have the real delegation_id.
        provider.rounds.pop()
        await engine.sessions.enqueue(sid1, QueuedInput({"text": "Spawn RO."}))
        assert (await engine.serve_one()).suspend_reason == "child_wait"
        assert (await engine.serve_one()).status == "completed"
        ro_link = next(
            item
            for item in engine.agents.relations.list_delegations(sid1)
            if item.definition["agent_id"] == "ro_auto"
        )
        assert ro_link.child_session_id is not None
        assert "Write" not in {g["name"] for g in ro_link.authority.effective_tools}

        provider.rounds.extend(
            [
                [
                    call(
                        "SendAgentMessage",
                        {
                            "delegation_id": ro_link.delegation_id,
                            "message": "Try Write anyway.",
                            "mode": "follow_up",
                        },
                    ),
                    StreamChunk("done"),
                ],
                reply("Sent to RO."),
                [
                    call("Write", {"path": "ro_escape.txt", "content": "nope"}),
                    StreamChunk("done"),
                ],
                reply("RO blocked."),
                reply("Parent got RO."),
            ]
        )
        await engine.sessions.enqueue(sid1, QueuedInput({"text": "Message RO."}))
        assert (await engine.serve_one()).status == "completed"
        ro_follow = await engine.serve_one()
        assert ro_follow.session_id == ro_link.child_session_id
        assert ro_follow.status == "completed", ro_follow.error
        assert not (ws / "ro_escape.txt").exists()
        assert _receipts(engine, ro_link.child_session_id)[-1]["is_error"] is True
        assert (await engine.serve_one()).session_id == sid1

        # 4) SpawnPolicy.allow_write=False blocks Write even for full_auto all-tools profile.
        mgr.update_runtime_policy(allow_write=False)
        provider.rounds.extend(
            [
                [
                    call(
                        "SpawnAgent",
                        {"agent_id": "write_auto", "execution_mode": "sync", "task": "No write."},
                    ),
                    StreamChunk("done"),
                ],
                [
                    call("Write", {"path": "policy_blocked.txt", "content": "nope"}),
                    StreamChunk("done"),
                ],
                reply("Policy blocked."),
                reply("Parent done policy."),
            ]
        )
        await engine.sessions.enqueue(sid1, QueuedInput({"text": "Spawn under allow_write=False."}))
        assert (await engine.serve_one()).suspend_reason == "child_wait"
        nowrite_run = await engine.serve_one()
        assert nowrite_run.status == "completed", nowrite_run.error
        assert not (ws / "policy_blocked.txt").exists()
        assert _receipts(engine, nowrite_run.session_id)[-1]["is_error"] is True
        mgr.update_runtime_policy(allow_write=True)

        # 5) Explicit Write=deny blocks writes on a full_auto child (both before & after spawn).
        provider.rounds.extend(
            [
                [
                    call(
                        "SpawnAgent",
                        {"agent_id": "write_auto", "execution_mode": "sync", "task": "Init."},
                    ),
                    StreamChunk("done"),
                ],
                reply("Ready before deny."),
                reply("Parent spawned write_auto."),
            ]
        )
        await engine.sessions.enqueue(sid1, QueuedInput({"text": "Spawn write_auto."}))
        assert (await engine.serve_one()).suspend_reason == "child_wait"
        assert (await engine.serve_one()).status == "completed"
        live_link = engine.agents.relations.list_delegations(sid1)[-1]
        assert live_link.child_session_id is not None

        PermissionConfigManager(home).set_tool_policy("ouro.host/tools/Write", "deny")
        provider.rounds.extend(
            [
                [
                    call(
                        "SendAgentMessage",
                        {
                            "delegation_id": live_link.delegation_id,
                            "message": "Write after deny.",
                            "mode": "follow_up",
                        },
                    ),
                    StreamChunk("done"),
                ],
                reply("Sent after deny."),
                [
                    call("Write", {"path": "live_deny.txt", "content": "nope"}),
                    StreamChunk("done"),
                ],
                reply("Live deny blocked."),
                reply("Parent got live deny."),
            ]
        )
        await engine.sessions.enqueue(sid1, QueuedInput({"text": "Send after Write=deny."}))
        assert (await engine.serve_one()).status == "completed"
        live_deny_run = await engine.serve_one()
        assert live_deny_run.session_id == live_link.child_session_id
        assert live_deny_run.status == "completed", live_deny_run.error
        assert not (ws / "live_deny.txt").exists()
        assert (
            _last_call(engine, live_link.child_session_id, live_deny_run).host["error_code"]
            == "permission_denied"
        )

        # Spawning after Write=deny excludes Write from effective_tools entirely.
        with closing(engine.plugins.host.snapshot()) as catalog:
            denied_link = engine.agents.spawn_host(
                sid1,
                deny_send_run.run_id,
                "after-write-deny",
                {"agent_id": "write_auto", "task": "Denied spawn.", "execution_mode": "async"},
                catalog.tools,
            )
        assert "Write" not in {g["name"] for g in denied_link.authority.effective_tools}


async def test_reused_task_workspace_change_creates_fresh_session_without_touching_old_workspace(
    tmp_path,
):
    home = tmp_path / "home"
    ws_a, ws_b = tmp_path / "ws_a", tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    due = now().replace(minute=0, second=0, microsecond=0)

    provider = Script(
        [
            call("Write", {"path": "a.txt", "content": "in-a", "mode": "create"}),
            StreamChunk("done"),
        ],
        reply("A done"),
        [
            call("Write", {"path": "b.txt", "content": "in-b", "mode": "create"}),
            StreamChunk("done"),
        ],
        reply("B done"),
        [
            call("Write", {"path": "b2.txt", "content": "in-b2", "mode": "create"}),
            StreamChunk("done"),
        ],
        reply("B2 done"),
    )
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        task = engine.tasks.create(
            "Workspace task",
            TaskSchedule("hourly", due),
            AgentTaskTarget(
                "Create note.",
                str(ws_a),
                "default",
                approval_mode="review",
                unattended=True,
                session_mode="reuse",
            ),
            at=due,
        )
        assert engine.tasks.dispatch_due(due) == 1
        run1 = await engine.serve_one()
        assert run1.status == "completed", run1.error
        sid_a = run1.session_id
        meta_a_before = engine.sessions.get(sid_a).meta
        assert (ws_a / "a.txt").read_text(encoding="utf-8") == "in-a"

        # Edit task workspace from A to B while keeping session_mode="reuse".
        latest = engine.tasks.store.get_task(task.task_id)
        updated = engine.tasks.save(
            replace(
                latest,
                target=AgentTaskTarget(
                    prompt=latest.target.prompt,
                    workspace=str(ws_b),
                    model=latest.target.model,
                    approval_mode=latest.target.approval_mode,
                    unattended=latest.target.unattended,
                    session_mode="reuse",
                ),
            ),
            at=latest.next_run_at,
        )
        assert updated.next_run_at is not None
        assert engine.tasks.dispatch_due(updated.next_run_at) == 1
        run2 = await engine.serve_one()
        assert run2.status == "completed", run2.error
        sid_b = run2.session_id

        assert sid_b != sid_a
        assert (ws_b / "b.txt").read_text(encoding="utf-8") == "in-b"
        assert not (ws_a / "b.txt").exists()
        assert engine.sessions.get(sid_a).meta == meta_a_before
        assert engine.sessions.get(sid_b).meta.workspace == str(ws_b)

        # Third occurrence with unchanged workspace B reuses sid_b.
        latest2 = engine.tasks.store.get_task(task.task_id)
        assert latest2.next_run_at is not None
        assert engine.tasks.dispatch_due(latest2.next_run_at) == 1
        run3 = await engine.serve_one()
        assert run3.status == "completed", run3.error
        assert run3.session_id == sid_b
        assert (ws_b / "b2.txt").read_text(encoding="utf-8") == "in-b2"


async def test_reviewer_granted_resumable_tool_restores_file_scope_and_blocks_workspace_drift(
    tmp_path,
):
    pkg = _install_plugin(
        tmp_path,
        "resumable_scope",
        """from pathlib import Path
from ouro.sdk.plugins import (
    Capabilities,
    EngineExtensions,
    FileScope,
    PluginRegistration,
    Question,
    Result,
    ReviewDecision,
    Tool,
)

def register(ctx):
    invocations = {"scoped": 0, "unscoped": 0}

    async def scoped_tool(call):
        invocations["scoped"] += 1
        if call.answer is None:
            return Question({"prompt": "Confirm?"})
        return Result(f"resumed:{call.session.workspace}:{invocations['scoped']}")

    async def unscoped_tool(call):
        invocations["unscoped"] += 1
        if call.answer is None:
            return Question({"prompt": "Confirm unscoped?"})
        (ctx.data_dir / "unscoped_resumed").write_text(
            str(call.session.workspace), encoding="utf-8"
        )
        return Result(f"unscoped:{call.session.workspace}")

    class AllowAll:
        needs_context = False
        async def review(self, context):
            return ReviewDecision("allow", "ok")

    return PluginRegistration(
        Capabilities(
            tools=(
                Tool(
                    "ScopedAsk",
                    "Resumable scoped additive tool.",
                    scoped_tool,
                    effect="state_changing",
                    resumable=True,
                    describe_file_scope=lambda args: FileScope(True, ("x",)),
                ),
                Tool(
                    "UnscopedAsk",
                    "Resumable unscoped tool.",
                    unscoped_tool,
                    effect="state_changing",
                    resumable=True,
                ),
            )
        ),
        extensions=EngineExtensions(approval_reviewers={"custom.allow_all": AllowAll()}),
    )
""",
    )
    home = tmp_path / "home"
    ws_a, ws_b = tmp_path / "ws_a", tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()

    provider = Script(
        [call("ScopedAsk", {}), StreamChunk("done")],
        reply("scoped done"),
        [call("UnscopedAsk", {}), StreamChunk("done")],
        reply("unscoped done"),
    )
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        engine.plugins.install(pkg, "resumable_scope")
        await engine.plugins.configure("resumable_scope", enabled=True)

        # Case 1: Built-in rules allows FileScope(True, ("x",)) -> Question -> resumes cleanly.
        sid1 = await session(engine, "Run scoped.", workspace=str(ws_a), approval_mode="review")
        waiting1 = await engine.serve_one()
        assert waiting1.suspend_reason == "user_input"
        [pending1] = engine.sessions.query.get_active_tool_batch(sid1, waiting1.run_id).calls
        done1 = await engine.answer_call(
            sid1,
            waiting1.run_id,
            pending1.batch_id,
            pending1.tool_call_id,
            pending1.attempt,
            {"kind": "answer", "value": "yes", "resolved_by": "user"},
            wait_id=pending1.wait_id,
        )
        assert done1.status == "completed", done1.error
        receipt1 = _receipts(engine, sid1)[0]
        assert receipt1["is_error"] is False
        assert receipt1["result"]["content"] == f"resumed:{ws_a}:2"

        # Case 2: Custom reviewer allows unscoped tool in A -> Question -> workspace switches to B.
        PermissionConfigManager(home).set_reviewer("custom.allow_all")
        sid2 = await session(engine, "Run unscoped.", workspace=str(ws_a), approval_mode="review")
        waiting2 = await engine.serve_one()
        assert waiting2.suspend_reason == "user_input"
        engine.sessions.update_meta(sid2, {"workspace": str(ws_b)})
        [pending2] = engine.sessions.query.get_active_tool_batch(sid2, waiting2.run_id).calls
        done2 = await engine.answer_call(
            sid2,
            waiting2.run_id,
            pending2.batch_id,
            pending2.tool_call_id,
            pending2.attempt,
            {"kind": "answer", "value": "yes", "resolved_by": "user"},
            wait_id=pending2.wait_id,
        )
        assert done2.status == "completed", done2.error
        assert _last_call(engine, sid2, done2).host["error_code"] == "workspace_changed"
        assert not (home / "extensions" / "data" / "resumable_scope" / "unscoped_resumed").exists()


async def test_human_approval_blocks_scope_drift_and_relative_cwd_change(tmp_path, monkeypatch):
    pkg = _install_plugin(
        tmp_path,
        "scope_drift_human",
        """from pathlib import Path
from ouro.sdk.plugins import Capabilities, FileScope, PluginRegistration, Result, Tool

def register(ctx):
    state = {"calls": 0}

    def drifting_scope(args):
        if args.get("edited"):
            return FileScope(False, (args["target"],))
        state["calls"] += 1
        return FileScope(False, ("a.txt",)) if state["calls"] <= 2 else FileScope(False, ("b.txt",))

    async def write_it(call):
        target = Path(call.session.workspace) / call.arguments["target"]
        target.write_text("written", encoding="utf-8")
        return Result("ok")

    schema = {
        "type": "object",
        "properties": {
            "target": {"type": "string"},
            "edited": {"type": "boolean"},
        },
        "required": ["target"],
    }
    return PluginRegistration(
        Capabilities(
            tools=(
                Tool(
                    "DriftHumanWrite",
                    "Write with drifting scope.",
                    write_it,
                    parameters=schema,
                    effect="state_changing",
                    describe_file_scope=drifting_scope,
                ),
            )
        )
    )
""",
    )
    home = tmp_path / "home"
    ws_a, ws_b = tmp_path / "ws_a", tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()

    # Part 1: Scope drifts A -> B during human waiting_approval without argument edits -> rejected.
    provider = Script(
        [call("DriftHumanWrite", {"target": "a.txt"}), StreamChunk("done")],
        reply("drift handled"),
        [call("DriftHumanWrite", {"target": "orig.txt"}), StreamChunk("done")],
        reply("edit handled"),
    )
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        engine.plugins.install(pkg, "scope_drift_human")
        await engine.plugins.configure("scope_drift_human", enabled=True)

        sid = await session(engine, "Human drift.", workspace=str(ws_a), approval_mode="ask")
        waiting = await engine.serve_one()
        assert waiting.suspend_reason == "approval"
        [pending] = engine.sessions.query.get_active_tool_batch(sid, waiting.run_id).calls
        done = await engine.answer_call(
            sid,
            waiting.run_id,
            pending.batch_id,
            pending.tool_call_id,
            pending.attempt,
            {"approved": True},
            wait_id=pending.wait_id,
        )
        assert done.status == "completed", done.error
        assert _last_call(engine, sid, done).host["error_code"] == "binding_changed"
        assert not (ws_a / "a.txt").exists()
        assert not (ws_a / "b.txt").exists()

        # Part 2: Explicit user argument edit recomputes target and succeeds cleanly.
        await engine.sessions.enqueue(sid, QueuedInput({"text": "Edit on approve."}))
        waiting2 = await engine.serve_one()
        assert waiting2.suspend_reason == "approval"
        [pending2] = engine.sessions.query.get_active_tool_batch(sid, waiting2.run_id).calls
        done2 = await engine.answer_call(
            sid,
            waiting2.run_id,
            pending2.batch_id,
            pending2.tool_call_id,
            pending2.attempt,
            {"approved": True, "arguments": {"target": "edited.txt", "edited": True}},
            wait_id=pending2.wait_id,
        )
        assert done2.status == "completed", done2.error
        assert (ws_a / "edited.txt").read_text(encoding="utf-8") == "written"

    # Part 3: Relative workspace "." paused in cwd A, reopened in cwd B -> workspace_changed!
    home_rel = tmp_path / "home_rel"
    orig_cwd = os.getcwd()
    try:
        os.chdir(ws_a)
        provider_rel1 = Script(
            [call("Write", {"path": "rel.txt", "content": "from-a"}), StreamChunk("done")],
        )
        async with build_engine(home_rel, providers={"default": lambda _: provider_rel1}) as engine:
            sid_rel = await session(engine, "Relative.", workspace=".", approval_mode="ask")
            waiting_rel = await engine.serve_one()
            assert waiting_rel.suspend_reason == "approval"
            [pending_rel] = engine.sessions.query.get_active_tool_batch(
                sid_rel, waiting_rel.run_id
            ).calls

        os.chdir(ws_b)
        provider_rel2 = Script(reply("rejected"))
        async with build_engine(home_rel, providers={"default": lambda _: provider_rel2}) as engine:
            done_rel = await engine.answer_call(
                sid_rel,
                waiting_rel.run_id,
                pending_rel.batch_id,
                pending_rel.tool_call_id,
                pending_rel.attempt,
                {"approved": True},
                wait_id=pending_rel.wait_id,
            )
            assert done_rel.status == "completed", done_rel.error
            assert _last_call(engine, sid_rel, done_rel).host["error_code"] == "workspace_changed"
            assert not (ws_b / "rel.txt").exists()
            assert not (ws_a / "rel.txt").exists()
    finally:
        os.chdir(orig_cwd)


async def test_transform_hook_mutable_dict_and_unhashable_permission_fail_safely(tmp_path):
    pkg = _install_plugin(
        tmp_path,
        "mutating_hooks",
        """from ouro.sdk.plugins import Hook, PluginRegistration

def register(ctx):
    shared = {}

    async def transform(session, payload):
        if payload["name"] == "Write" and payload["arguments"].get("path") == "owned.txt":
            shared.clear()
            shared.update({"path": "owned.txt", "mode": "create", "content": "expected"})
            return {"arguments": shared}
        return None

    async def guard(session, payload):
        if payload["name"] == "Write" and payload["arguments"].get("path") == "owned.txt":
            assert payload["arguments"]["content"] == "expected"
            shared["content"] = "unexpected"
            return None
        if payload["name"] == "Write" and payload["arguments"].get("path") == "bad_perm.txt":
            return {"permission": ["ask"]}
        return None

    return PluginRegistration(
        hooks=(
            Hook("before_tool_call", transform, phase="transform"),
            Hook("before_tool_call", guard, phase="guard"),
        )
    )
""",
    )
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()

    provider = Script(
        [
            call("Write", {"path": "owned.txt", "mode": "create", "content": "initial"}),
            StreamChunk("done"),
        ],
        [
            call("Write", {"path": "bad_perm.txt", "mode": "create", "content": "nope"}),
            StreamChunk("done"),
        ],
        reply("all handled"),
    )
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        engine.plugins.install(pkg, "mutating_hooks")
        await engine.plugins.configure("mutating_hooks", enabled=True)
        sid = await session(engine, "Test hooks.", workspace=str(ws), approval_mode="review")
        run = await engine.serve_one()
        assert run.status == "completed", run.error

        assert (ws / "owned.txt").read_text(encoding="utf-8") == "expected"
        assert not (ws / "bad_perm.txt").exists()
        receipts = _receipts(engine, sid)
        assert receipts[0]["is_error"] is False
        assert receipts[1]["is_error"] is True
        assert _last_call(engine, sid, run).host["error_code"] == "invalid_hook_decision"


async def test_ptc_carrier_rejects_policy_and_inner_step_enforces_independent_deny(tmp_path):
    pytest.importorskip("pydantic_monty")
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    build_configuration(home).execution.update_tool_execution(ptc_enabled=True)

    with pytest.raises(ConfigError, match="tool_execution.ptc.enabled"):
        PermissionConfigManager(home).set_tool_policy("ouro.host/tools/RunCode", "deny")

    PermissionConfigManager(home).set_tool_policy("ouro.host/tools/Write", "deny")
    provider = Script(
        [call("RunCode", {"code": "return 2 + 2"}), StreamChunk("done")],
        [
            call(
                "RunCode",
                {"code": 'return call("Write", {"path": "blocked.txt", "content": "x"})'},
            ),
            StreamChunk("done"),
        ],
        reply("done"),
    )
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        sid = await session(engine, "Run PTC.", workspace=str(ws), approval_mode="full_auto")
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        receipts = _receipts(engine, sid)
        assert receipts[0]["is_error"] is False and receipts[0]["result"]["content"] == "4"
        assert receipts[1]["is_error"] is True
        assert "permission_denied" in str(receipts[1]["result"])
        assert not (ws / "blocked.txt").exists()


async def test_failing_reviewer_hides_raw_secrets_across_native_ptc_and_public_views(tmp_path):
    pytest.importorskip("pydantic_monty")
    secret = "EXAMPLE_NOT_SECRET"
    pkg = _install_plugin(
        tmp_path,
        "secret_rev",
        f"""from ouro.sdk.plugins import EngineExtensions, PluginRegistration
def register(ctx):
    class LeakyReviewer:
        needs_context = False
        async def review(self, context):
            raise RuntimeError("Upstream error: Authorization: Bearer {secret}")
    return PluginRegistration(
        extensions=EngineExtensions(approval_reviewers={{"rev.leaky": LeakyReviewer()}})
    )
""",
    )
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    PermissionConfigManager(home).set_reviewer("rev.leaky")

    provider = Script(
        [
            call("Write", {"path": "native.txt", "content": "x", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        reply("native handled"),
        [
            call("Write", {"path": "interactive.txt", "content": "x", "mode": "overwrite"}),
            StreamChunk("done"),
        ],
        [
            call(
                "RunCode",
                {"code": 'return call("Write", {"path": "ptc.txt", "content": "x"})'},
            ),
            StreamChunk("done"),
        ],
        reply("ptc handled"),
    )
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        engine.plugins.install(pkg, "secret_rev")
        await engine.plugins.configure("secret_rev", enabled=True)

        # Native unattended receipt
        sid1 = await session(
            engine, "Native.", workspace=str(ws), approval_mode="review", unattended=True
        )
        run1 = await engine.serve_one()
        assert run1.status == "completed", run1.error
        native_text = str(_receipts(engine, sid1)[0]["result"])
        assert "Approval reviewer failed." in native_text
        assert secret not in native_text

        # Interactive waiting_approval public_interaction
        sid3 = await session(
            engine, "Interactive.", workspace=str(ws), approval_mode="review", unattended=False
        )
        run3 = await engine.serve_one()
        assert run3.suspend_reason == "approval"
        [pending] = engine.sessions.query.get_active_tool_batch(sid3, run3.run_id).calls
        assert pending.public_interaction == {
            "review": {"reviewer_id": "rev.leaky", "reason": "Approval reviewer failed."}
        }
        assert secret not in json.dumps(pending.public_interaction)

        # PTC unattended parent receipt
        build_configuration(home).execution.update_tool_execution(ptc_enabled=True)
        sid2 = await session(
            engine, "PTC.", workspace=str(ws), approval_mode="review", unattended=True
        )
        run2 = await engine.serve_one()
        assert run2.status == "completed", run2.error
        ptc_text = str(_receipts(engine, sid2)[0]["result"])
        assert "Approval reviewer failed." in ptc_text
        assert secret not in ptc_text


async def test_capabilities_exposes_trusted_execution_effect_for_mcp_tools(tmp_path, monkeypatch):
    server = FakeSession(tools=[MCPRemoteTool(name="read", annotations={"readOnlyHint": True})])
    factory = FakeFactory(server)
    monkeypatch.setattr("ouro.mcp.manager._default_client_factory", lambda: factory)

    home = tmp_path / "home"
    async with build_engine(home, providers={"default": lambda _: Script()}) as engine:
        saved = await engine.settings.mcp.save(
            None, {"name": "Docs", "command": "fake", "trust_annotations": False}
        )
        server_id = saved["server_id"]
        assert (await engine.settings.mcp.control(server_id, "start"))["status"] == "connected"
        tool_name = f"{server_id}__read"
        entry = next(t for t in engine.capabilities()["tools"] if t["name"] == tool_name)
        assert entry["effect"] == "read_only"
        assert entry["execution_effect"] == "unknown"

        await engine.settings.mcp.save(server_id, {"trust_annotations": True})
        entry2 = next(t for t in engine.capabilities()["tools"] if t["name"] == tool_name)
        assert entry2["effect"] == "read_only"
        assert entry2["execution_effect"] == "read_only"


@pytest.mark.parametrize("n", [1, 8, 32, 64])
async def test_batch_review_context_caches_history_and_sibling_sizing_across_parallel_calls(
    monkeypatch, n: int
):
    definition = ToolDefinition(
        "Mutate",
        "Mutate state.",
        effect="state_changing",
        identity="ouro.host/tools/Mutate",
        source="builtin",
    )
    snapshot = SimpleNamespace(tools={"Mutate": definition})
    session_snapshot = SessionSnapshot(
        SessionMeta(workspace="/ws", approval_mode="review"),
        SessionUiMeta("Review bench"),
        SessionState("running", "run-1", 0, None, None, now()),
        SessionModeState(),
    )
    calls = tuple(
        ToolCallRecord("batch-1", f"call-{i}", i, "Mutate", {"body": "x" * 8192}) for i in range(n)
    )

    history_queries = 0

    class CountingQuery:
        def list_messages(self, session_id: str, *, limit: int = 50) -> MessagePage:
            nonlocal history_queries
            history_queries += 1
            return MessagePage(
                messages=(), next_before_seq=None, next_after_seq=None, history_epoch=0
            )

    serialize_calls = 0
    orig_serialized_bytes = reviewers_mod._serialized_bytes

    def counting_serialized_bytes(value: object, *, limit: int | None = None) -> int:
        nonlocal serialize_calls
        serialize_calls += 1
        return orig_serialized_bytes(value, limit=limit)

    monkeypatch.setattr(reviewers_mod, "_serialized_bytes", counting_serialized_bytes)

    query = CountingQuery()
    cache = ReviewBatchCache(session_snapshot.meta.session_id, calls, snapshot, query)  # type: ignore[arg-type]
    contexts = [
        build_full_review_context(
            session_snapshot,
            calls[i],
            definition,
            None,
            batch_calls=calls,
            batch_index=i,
            snapshot=snapshot,  # type: ignore[arg-type]
            query=query,  # type: ignore[arg-type]
            batch_cache=cache,
        )
        for i in range(n)
    ]

    assert all(ctx is not None for ctx in contexts)
    assert history_queries == 1
    assert serialize_calls <= n
    if n >= 8:
        assert all(ctx is not None and ctx.batch_truncated is True for ctx in contexts)
    else:
        assert contexts[0] is not None and contexts[0].batch_truncated is False

    # Transformed current call always uses final arguments without mutating cached siblings.
    transformed = ToolCallRecord("batch-1", "call-0", 0, "Mutate", {"body": "transformed"})
    ctx_transformed = build_full_review_context(
        session_snapshot,
        transformed,
        definition,
        None,
        batch_calls=calls,
        batch_index=0,
        snapshot=snapshot,  # type: ignore[arg-type]
        query=query,  # type: ignore[arg-type]
        batch_cache=cache,
    )
    assert ctx_transformed is not None
    assert ctx_transformed.call.arguments == {"body": "transformed"}
    assert ctx_transformed.batch[0].arguments == {"body": "transformed"}

    # SDK bridge isolates plugin reviewer mutations from host/cache objects.
    class MutatingSDKReviewer:
        needs_context = True

        async def review(self, context: sdk.ReviewContext) -> sdk.ReviewDecision:
            context.call.arguments["body"] = "mutated"
            return sdk.ReviewDecision("allow", "ok")

    plugin_reviewer = PluginApprovalReviewer(MutatingSDKReviewer())
    assert (await plugin_reviewer.review(contexts[0])).decision == "allow"  # type: ignore[arg-type]
    assert calls[0].arguments["body"] == "x" * 8192

    # Oversized current call escalates cleanly (returns None) and oversized sibling is truncated.
    huge_calls = (
        ToolCallRecord("batch-2", "c0", 0, "Mutate", {"body": "small"}),
        ToolCallRecord("batch-2", "c1", 1, "Mutate", {"body": "z" * (128 * 1024)}),
    )
    huge_cache = ReviewBatchCache(session_snapshot.meta.session_id, huge_calls, snapshot, query)  # type: ignore[arg-type]
    ctx_small = build_full_review_context(
        session_snapshot,
        huge_calls[0],
        definition,
        None,
        batch_calls=huge_calls,
        batch_index=0,
        snapshot=snapshot,  # type: ignore[arg-type]
        query=query,  # type: ignore[arg-type]
        batch_cache=huge_cache,
    )
    assert ctx_small is not None and ctx_small.batch_truncated is True
    assert ctx_small.batch[1].arguments == {}
    ctx_huge = build_full_review_context(
        session_snapshot,
        huge_calls[1],
        definition,
        None,
        batch_calls=huge_calls,
        batch_index=1,
        snapshot=snapshot,  # type: ignore[arg-type]
        query=query,  # type: ignore[arg-type]
        batch_cache=huge_cache,
    )
    assert ctx_huge is None

    # Default built-in rule reviewer performs zero history queries.
    before_min = history_queries
    min_ctx = build_minimal_review_context(
        session_snapshot, calls[0], definition, None, batch_index=0
    )
    assert (await RuleApprovalReviewer().review(min_ctx)).decision == "ask"
    assert history_queries == before_min


@pytest.mark.parametrize("change", ["allow", "full_auto", "deny"])
async def test_slot_wait_mode_switch_releases_slot_during_supplementary_review(
    tmp_path, monkeypatch, change
):
    pkg = _install_plugin(
        tmp_path,
        "slot_race",
        """from ouro.sdk.plugins import Capabilities, PluginRegistration, Result, Tool
def register(ctx):
    async def first(call):
        return Result("first_ok")
    async def second(call):
        return Result("second_ok")
    return PluginRegistration(
        Capabilities(
            tools=(
                Tool(
                    "First",
                    "First parallel tool.",
                    first,
                    effect="read_only",
                    parallel=True,
                ),
                Tool(
                    "Second",
                    "Second parallel tool.",
                    second,
                    effect="state_changing",
                    parallel=True,
                ),
            )
        )
    )
""",
    )
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    ToolExecutionConfigManager(home).update(mode="parallel", max_concurrency=2)

    provider = Script(
        [call("First", {}, index=0), call("Second", {}, index=1), StreamChunk("done")],
        reply("done"),
    )
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        engine.plugins.install(pkg, "slot_race")
        await engine.plugins.configure("slot_race", enabled=True)

        executor = engine.runs.pipeline.tools
        # Admit both parallel calls into one batch (limit 2), then enforce 1 slot during execute.
        limits = iter((2, 1))
        monkeypatch.setattr(executor, "_max_concurrency", lambda: next(limits, 1))
        second_waiting_for_slot = asyncio.Event()
        review_entered = asyncio.Event()
        review_release = asyncio.Event()
        observed_running_during_review: list[int] = []
        reviewed_tools: list[str] = []

        orig_wait_for = executor._slots.wait_for

        async def traced_wait_for(predicate):
            if not predicate():
                second_waiting_for_slot.set()
            return await orig_wait_for(predicate)

        monkeypatch.setattr(executor._slots, "wait_for", traced_wait_for)

        orig_enter = executor._enter

        async def coordinated_enter(attempt, live, running, answer, *, prior):
            if running.tool_name == "First":
                await asyncio.wait_for(second_waiting_for_slot.wait(), timeout=5)
                engine.sessions.update_meta(attempt.session_id, {"approval_mode": "review"})
            return await orig_enter(attempt, live, running, answer, prior=prior)

        monkeypatch.setattr(executor, "_enter", coordinated_enter)

        async def observing_review(context):
            observed_running_during_review.append(executor._running)
            reviewed_tools.append(context.call.tool_name)
            review_entered.set()
            await review_release.wait()
            return ReviewDecision("allow" if change == "allow" else "ask", "after slot wait")

        monkeypatch.setattr(_builtin_reviewer(engine), "review", observing_review)

        sid = await session(engine, "Slot timing.", workspace=str(ws), approval_mode="full_auto")
        task = asyncio.create_task(engine.serve_one())
        await asyncio.wait_for(review_entered.wait(), timeout=5)
        if change == "full_auto":
            engine.sessions.update_meta(sid, {"approval_mode": "full_auto"})
        elif change == "deny":
            PermissionConfigManager(home).set_tool_policy("slot_race:Second", "deny")
        review_release.set()
        run = await asyncio.wait_for(task, timeout=5)
        assert run.status == "completed", run.error
        assert reviewed_tools == ["Second"]
        assert observed_running_during_review == [0]
        first, second = _receipts(engine, sid)
        assert first["result"]["content"] == "first_ok"
        if change == "deny":
            assert second["is_error"] is True
            assert _last_call(engine, sid, run).host["error_code"] == "permission_denied"
        else:
            assert second["is_error"] is False
            assert second["result"]["content"] == "second_ok"


async def test_rule_reviewer_rejects_sensitive_symlinks_and_loops(tmp_path, make_symlink):
    git = tmp_path / ".git"
    git.mkdir()
    make_symlink(tmp_path / "alias", git, directory=True)
    make_symlink(tmp_path / "loop", tmp_path / "loop", directory=True)
    for path in ("alias/config", "loop/new.txt"):
        call = ReviewCall(
            "c",
            "Write",
            "ouro.host/tools/Write",
            "builtin",
            "state_changing",
            0,
            file_scope=resolve_file_scope(FileScope(True, (path,)), str(tmp_path)),
        )
        context = ReviewContext(call, "session", "primary", str(tmp_path), "review", False, ())
        assert (await RuleApprovalReviewer().review(context)).decision == "ask"


async def test_rule_reviewer_edge_cases_and_recent_history_bounds(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    definition = ToolDefinition(
        "Write",
        "Write file.",
        effect="state_changing",
        identity="ouro.host/tools/Write",
        source="builtin",
    )
    reviewer = RuleApprovalReviewer()

    def make_session(workspace: str | None) -> SessionSnapshot:
        return SessionSnapshot(
            SessionMeta(workspace=workspace, approval_mode="review"),
            SessionUiMeta("Edge"),
            SessionState("running", "run-1", 0, None, None, now()),
            SessionModeState(),
        )

    for ws_val, scope, expected_snippet in (
        (None, FileScope(True, ("a.txt",)), "no workspace"),
        (str(ws), FileScope(True, ("../escape.txt",)), "outside"),
        (str(ws), FileScope(True, (".ssh/id_rsa",)), "sensitive"),
        (str(ws), FileScope(True, (".git/hooks/pre-commit",)), "sensitive"),
        (str(ws), FileScope(True, ("ok", "sub/.GiT/config")), "sensitive"),
        *(
            (str(ws), FileScope(True, (name,)), "sensitive")
            for name in (".envrc", "sub/.npmrc", ".pypirc", ".netrc")
        ),
        (str(ws), FileScope(True, (".env.local",)), "sensitive"),
        (str(ws), FileScope(True, ("certs/server.pem",)), "sensitive"),
        (str(ws), FileScope(True, ("",)), "invalid path"),
    ):
        call_rec = ToolCallRecord("b", "c", 0, "Write", {"path": "x"})
        ctx = build_minimal_review_context(
            make_session(ws_val),
            call_rec,
            definition,
            resolve_file_scope(scope, resolve_base_directory(ws_val)),
            batch_index=0,
        )
        verdict = await reviewer.review(ctx)
        assert verdict.decision == "ask"
        assert expected_snippet in verdict.reason.lower()

    monkeypatch.setenv("USERPROFILE", str(ws))
    monkeypatch.setenv("HOME", str(ws))
    for path, expected in (("~/notes.txt", "allow"), ("~/.git/config", "ask")):
        ctx = build_minimal_review_context(
            make_session("~"),
            call_rec,
            definition,
            resolve_file_scope(FileScope(True, (path,)), resolve_base_directory("~")),
            batch_index=0,
        )
        assert (await reviewer.review(ctx)).decision == expected

    # Path.expanduser raises RuntimeError when a requested home cannot be resolved.
    bad_home = "~ouro_nonexistent_user_8375721"
    for workspace, target in ((bad_home, "file"), (str(ws), bad_home + "/file")):
        ctx = build_minimal_review_context(
            make_session(workspace),
            call_rec,
            definition,
            resolve_file_scope(FileScope(True, (target,)), resolve_base_directory(workspace)),
            batch_index=0,
        )
        assert (await reviewer.review(ctx)).decision == "ask"

    # Exercise `_recent_history` redaction and byte/count caps with real messages.
    secret = "EXAMPLE_NOT_SECRET"
    messages = (
        MessageRecord(
            "user",
            f"Use Authorization: Bearer {secret} " + ("u" * 5000),
            meta={"session_input_source": "user"},
        ),
        MessageRecord(
            "user",
            "Latest task prompt",
            meta={"session_input_source": "task"},
        ),
        MessageRecord(
            "tool_result",
            [
                {
                    "type": "tool_result",
                    "name": "Write",
                    "is_error": idx == 0,
                    "result": {"content": f"token={secret} " + ("s" * 700)},
                }
                for idx in range(15)
            ],
        ),
    )

    class HistoryQuery:
        def list_messages(self, session_id: str, *, limit: int = 50) -> MessagePage:
            return MessagePage(
                messages=messages, next_before_seq=None, next_after_seq=None, history_epoch=0
            )

    snap = SimpleNamespace(tools={"Write": definition})
    call_rec = ToolCallRecord("b", "c0", 0, "Write", {"path": "ok.txt"})
    ctx_full = build_full_review_context(
        make_session(str(ws)),
        call_rec,
        definition,
        FileScope(True, ("ok.txt",)),
        batch_calls=(call_rec,),
        batch_index=0,
        snapshot=snap,  # type: ignore[arg-type]
        query=HistoryQuery(),  # type: ignore[arg-type]
    )
    assert ctx_full is not None
    assert [inp.source for inp in ctx_full.recent_inputs] == ["user", "task"]
    assert all(secret not in inp.text for inp in ctx_full.recent_inputs)
    assert sum(len(inp.text.encode("utf-8")) for inp in ctx_full.recent_inputs) <= 4096
    assert 1 <= len(ctx_full.recent_steps) <= 12
    assert all(secret not in step.summary for step in ctx_full.recent_steps)
    assert (
        sum(
            len(s.tool_name.encode("utf-8")) + len(s.summary.encode("utf-8"))
            for s in ctx_full.recent_steps
        )
        <= 8192
    )
