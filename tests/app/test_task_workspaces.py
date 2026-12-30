"""Task targets remain bound to their configured directories across claims and restarts."""

import os
from dataclasses import replace

import pytest

from ouro.bootstrap import build_engine
from ouro.kernel.ports.provider import ProviderStreamEvent
from ouro.kernel.run import RunRecord
from ouro.kernel.schedule import TaskSchedule
from ouro.kernel.session import QueuedInput, SessionMeta, SessionUiMeta
from ouro.kernel.task import AgentTaskTarget, TaskExecution, TaskRecord
from ouro.kernel.values import now
from tests.app.support import Script
from tests.app.test_approval_architecture import _last_call
from tests.app.test_engine import call, reply


def _writer():
    return Script(
        [
            call("Write", {"path": "record.txt", "mode": "overwrite", "content": "ok"}),
            ProviderStreamEvent("done"),
        ],
        reply("done"),
    )


@pytest.mark.parametrize("initial", [".", "nested/work", "absolute", "~"])
@pytest.mark.parametrize("edit", ["unchanged", "equivalent", "different"])
async def test_task_workspace_across_restart(tmp_path, monkeypatch, initial, edit):
    home, a, b = tmp_path / "home", tmp_path / "a", tmp_path / "b"
    (a / "nested/work").mkdir(parents=True)
    b.mkdir()
    monkeypatch.chdir(a)
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(a))
    workspace = str(a) if initial == "absolute" else initial
    original = a / "nested/work" if initial == "nested/work" else a
    due = now().replace(minute=0, second=0, microsecond=0)
    provider = Script(reply("seed"))
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        task = engine.tasks.create(
            "Write",
            TaskSchedule("hourly", due),
            AgentTaskTarget(
                "Record.",
                workspace,
                "default",
                approval_mode="ask",
                unattended=True,
                session_mode="reuse",
            ),
            at=due,
        )
        assert task.target.workspace == str(original.resolve())
        assert engine.tasks.dispatch_due(due) == 1
        first = await engine.serve_one()
        assert first.status == "completed"
        previous = engine.sessions.update_meta(
            first.session_id, {"approval_mode": "full_auto", "unattended": False}
        )

    monkeypatch.chdir(b)
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(b))
    provider = _writer()
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        saved = engine.tasks.store.get_task(task.task_id)
        assert saved.target.workspace == str(original.resolve())
        if edit != "unchanged":
            path = os.path.relpath(original, b) if edit == "equivalent" else str(b)
            saved = engine.tasks.save(
                replace(saved, target=replace(saved.target, workspace=path)), at=saved.next_run_at
            )
        assert engine.tasks.dispatch_due(saved.next_run_at) == 1
        second = await engine.serve_one()
        assert second.status == "completed", second.error
        execution = engine.tasks.store.list_executions(task.task_id, limit=1)[0]
        assert execution.target == saved.target
        assert not (b / "record.txt").exists()
        if edit == "different":
            assert second.session_id != first.session_id
            meta = engine.sessions.get(second.session_id).meta
            assert (meta.workspace, meta.approval_mode, meta.unattended) == (
                str(b.resolve()),
                "ask",
                True,
            )
            assert _last_call(engine, second.session_id, second).host["error_code"] == (
                "approval_unattended_declined"
            )
            assert not (original / "record.txt").exists()
            assert engine.sessions.get(first.session_id).meta == previous
        else:
            assert second.session_id == first.session_id
            assert (original / "record.txt").read_text(encoding="utf-8") == "ok"


def _stored_task(engine, workspace, mode="reuse"):
    # Older records can lack a stable base. Bypass today's configuration entry point.
    due = now().replace(minute=0, second=0, microsecond=0)
    return engine.tasks.store.create_task(
        TaskRecord(
            "Stored",
            TaskSchedule("hourly", due),
            AgentTaskTarget("Write.", workspace, "default", approval_mode="ask", session_mode=mode),
            next_run_at=due,
        )
    )


async def test_queued_claim_keeps_its_target_after_task_edit(tmp_path, monkeypatch):
    home, a, b = tmp_path / "home", tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    monkeypatch.chdir(a)
    due = now().replace(minute=0, second=0, microsecond=0)
    async with build_engine(home) as engine:
        task = engine.tasks.create(
            "Scheduled",
            TaskSchedule("hourly", due),
            AgentTaskTarget("Write.", ".", "default", session_mode="reuse"),
            at=due,
        )
        assert engine.tasks.dispatch_due(due) == 1
        [claim] = engine.tasks.store.list_executions(task.task_id)
        engine.sessions.update_meta(claim.session_id, {"approval_mode": "full_auto"})
        active = engine.tasks.store.get_task(task.task_id)
        engine.tasks.save(replace(active, target=replace(active.target, workspace=str(b))))

    monkeypatch.chdir(b)
    provider = _writer()
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        run = await engine.serve_one()
        assert run.run_id == claim.run_id and run.status == "completed"
        assert (a / "record.txt").read_text(encoding="utf-8") == "ok"
        assert not (b / "record.txt").exists()
        assert engine.tasks.store.get_task(task.task_id).target.workspace == str(b.resolve())


@pytest.mark.parametrize("mode", ["new", "reuse"])
@pytest.mark.parametrize("workspace", [".", "nested/work", "~", ""])
async def test_unbound_schedule_pauses_until_explicitly_repaired(
    tmp_path, monkeypatch, caplog, mode, workspace
):
    home = tmp_path / "home"
    monkeypatch.chdir(tmp_path)
    async with build_engine(home) as engine:
        await engine.tasks.close()  # Seed a persisted task before the scheduler sees it.
        task = _stored_task(engine, workspace, mode)

    provider = Script(reply("ok"))
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        paused = engine.tasks.store.get_task(task.task_id)
        assert not paused.enabled and paused.status == "paused" and paused.next_run_at is None
        assert task.task_id in caplog.text and "workspace" in caplog.text
        assert not engine.tasks.store.list_executions(task.task_id)
        with pytest.raises(ValueError, match="workspace"):
            engine.tasks.save(replace(paused, enabled=True))
        fixed = engine.tasks.save(
            replace(paused, enabled=True, target=replace(paused.target, workspace=str(tmp_path)))
        )
        assert engine.tasks.dispatch_due(fixed.next_run_at) == 1
        assert (await engine.serve_one()).status == "completed"
        [execution] = engine.tasks.store.list_executions(task.task_id)
        assert execution.target == fixed.target


@pytest.mark.parametrize("raw", [".", "~"])
async def test_unbound_session_cannot_lend_its_approval_to_a_new_workspace(
    tmp_path, monkeypatch, raw
):
    monkeypatch.chdir(tmp_path)
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    provider = _writer()
    async with build_engine(tmp_path / "home", providers={"default": lambda _: provider}) as engine:
        task = _stored_task(engine, str(tmp_path))
        sid = engine.sessions.create(
            SessionMeta(workspace=raw, approval_mode="full_auto"), SessionUiMeta()
        ).meta.session_id
        prior = TaskExecution(task.task_id, task.next_run_at, sid, "prior", target=task.target)
        engine.tasks.store.record_execution(prior)
        engine.tasks.store.record_execution(replace(prior, status="completed"))
        due = engine.tasks.store.get_task(task.task_id).next_run_at
        assert engine.tasks.dispatch_due(due) == 1
        run = await engine.serve_one()
        assert run.session_id != sid
        assert _last_call(engine, run.session_id, run).host["error_code"] == (
            "approval_unattended_declined"
        )
        assert not (tmp_path / "record.txt").exists()


@pytest.mark.parametrize("phase", ["claimed", "input", "queued", "running"])
@pytest.mark.parametrize("workspace", [".", "~", "session_changed"])
async def test_unverified_claim_stops_before_queue_recovery(
    tmp_path, monkeypatch, phase, workspace
):
    home, a, b = tmp_path / "home", tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    monkeypatch.chdir(a)
    monkeypatch.setenv("USERPROFILE", str(a))
    monkeypatch.setenv("HOME", str(a))
    async with build_engine(home) as engine:
        await engine.tasks.close()  # Preserve the exact interruption point until restart.
        changed = workspace == "session_changed"
        task = _stored_task(engine, str(a) if changed else workspace)
        sid = engine.sessions.create(
            SessionMeta(workspace=str(b) if changed else workspace, approval_mode="full_auto"),
            SessionUiMeta(),
        ).meta.session_id
        claim = TaskExecution(task.task_id, task.next_run_at, sid, "scheduled", target=task.target)
        engine.tasks.store.record_execution(claim)
        if phase == "input":
            engine.sessions.ledger.enqueue_input(
                sid,
                QueuedInput(
                    {"text": "Write.", "execution_id": claim.execution_id},
                    source="task",
                    input_id=claim.run_id,
                    created_at=claim.claimed_at,
                ),
            )
        if phase in {"queued", "running"}:
            engine.sessions.ledger.start_run(
                sid,
                RunRecord(sid, 0, run_id=claim.run_id, origin="task"),
                consumed_input_ids=(),
                messages=(),
                queued=phase == "queued",
            )

    monkeypatch.chdir(b)
    monkeypatch.setenv("USERPROFILE", str(b))
    monkeypatch.setenv("HOME", str(b))
    async with build_engine(home, providers={"default": lambda _: _writer()}) as engine:
        [stopped] = engine.tasks.store.list_executions(task.task_id)
        assert stopped.status in {"failed", "interrupted"}
        assert "workspace" in stopped.error
        assert stopped.target == claim.target
        assert not engine.tasks.store.get_task(task.task_id).active_execution_id
        assert not engine.sessions.get(sid).state.active_run_id
        assert not engine.sessions.query.list_queued_inputs(sid)
        assert not engine.runs.scheduler.pending
        assert not (b / "record.txt").exists()
        if phase in {"queued", "running"}:
            run = engine.sessions.query.get_run(sid, claim.run_id)
            assert run.termination_reason == "aborted" and run.error == stopped.error
