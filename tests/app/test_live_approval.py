"""Change live session settings at a deterministic point inside a tool or reviewer."""

import asyncio
import sys
from types import SimpleNamespace

import pytest

from ouro.bootstrap import build_engine
from ouro.config.runtime import RuntimeSettingsResolver
from ouro.kernel.errors import ConflictError
from ouro.kernel.ports.provider import ProviderStreamEvent
from ouro.kernel.session import QueuedInput, SessionFork
from tests.app.support import Script
from tests.app.test_approval_architecture import _install_plugin, _last_call, _receipts
from tests.app.test_engine import call, reply
from tests.app.test_engine_extensions import session


@pytest.fixture
def gate(monkeypatch):
    state = SimpleNamespace(
        entered=asyncio.Event(), release=asyncio.Event(), calls=0, resumed=[], verdict="ask"
    )
    monkeypatch.setitem(sys.modules, "_approval_gate", state)
    return state


async def _pending_run(engine, gate):
    task = asyncio.create_task(engine.serve_one())
    await asyncio.wait_for(gate.entered.wait(), timeout=5)
    return task


async def _answer(engine, sid, run, data):
    [pending] = engine.sessions.query.get_active_tool_batch(sid, run.run_id).latest
    return await engine.answer_call(
        sid,
        run.run_id,
        pending.batch_id,
        pending.tool_call_id,
        pending.attempt,
        data,
        wait_id=pending.wait_id,
    )


_QUESTION_PLUGIN = """import _approval_gate as gate
from ouro.sdk.plugins import Capabilities, PluginRegistration, Question, Result, Tool

def register(ctx):
    async def delayed(call):
        gate.calls += 1
        if call.answer is None:
            gate.entered.set()
            await gate.release.wait()
            return Question({"question": "Choose?"})
        gate.resumed.append((call.answer["kind"], call.session.unattended))
        if gate.reask:
            return Question({"question": "Again?"})
        return Result("answered")

    return PluginRegistration(Capabilities(tools=(
        Tool("Delayed", "Ask.", delayed, effect="control", resumable=True,
             supports_unattended=gate.supports_unattended),
    )))
"""


@pytest.mark.parametrize("case", ["manual", "automatic", "unsupported", "reask", "existing"])
async def test_question_uses_presence_when_returned(tmp_path, gate, case):
    gate.reask = case == "reask"
    gate.supports_unattended = case != "unsupported"
    pkg = _install_plugin(tmp_path, "delayed", _QUESTION_PLUGIN)
    provider = Script([call("Delayed"), ProviderStreamEvent("done")], reply("done"))
    async with build_engine(tmp_path / "home", providers={"default": lambda _: provider}) as engine:
        await engine.plugins.install(pkg, "delayed")
        await engine.plugins.configure("delayed", enabled=True)
        sid = await session(
            engine,
            "Ask.",
            workspace=str(tmp_path),
            approval_mode="review",
            unattended=case == "manual",
        )
        with engine.runs.events.subscribe(sid, {}) as events:
            task = await _pending_run(engine, gate)
            rid = engine.sessions.get(sid).state.active_run_id
            [active] = engine.sessions.query.get_active_tool_batch(sid, rid).latest
            assert active.status == "running"
            if case != "existing":
                engine.sessions.update_meta(sid, {"unattended": case != "manual"})
            gate.release.set()
            run = await asyncio.wait_for(task, timeout=5)
            questions = []
            while not events.empty():
                event = events.get_nowait()
                if event.kind == "ask_user_requested":
                    questions.append(event.payload)

        if case in {"manual", "existing"}:
            assert run.suspend_reason == "user_input"
            assert gate.calls == 1 and not gate.resumed and not questions
            if case == "existing":
                engine.sessions.update_meta(sid, {"unattended": True})
                [pending] = engine.sessions.query.get_active_tool_batch(sid, run.run_id).latest
                assert pending.status == "waiting_user" and gate.calls == 1
                return
            run = await _answer(engine, sid, run, {"kind": "answer", "value": "manual"})
            assert gate.resumed == [("answer", False)]
        else:
            assert len(questions) == (2 if case == "reask" else 1)
            assert all(q["unattended"] is True and q["will_suspend"] is False for q in questions)
            assert gate.resumed == ([] if case == "unsupported" else [("unattended", True)])
        assert run.status == "completed", run.error
        assert gate.calls == (1 if case == "unsupported" else 2)
        if case in {"unsupported", "reask"}:
            assert _last_call(engine, sid, run).host["error_code"] == "input_unavailable"
        else:
            assert _receipts(engine, sid)[0]["result"]["content"] == "answered"


_REVIEW_PLUGIN = """import _approval_gate as gate
from ouro.sdk.plugins import EngineExtensions, PluginRegistration, ReviewDecision

def register(ctx):
    class Reviewer:
        needs_context = True

        async def review(self, context):
            gate.calls += 1
            gate.entered.set()
            await gate.release.wait()
            if gate.verdict == "error":
                raise RuntimeError("boom secret=TOKEN_123")
            if gate.verdict == "allow":
                return ReviewDecision("allow", "Looks safe.")
            return ReviewDecision("ask", "I need to check.")

    extensions = EngineExtensions(approval_reviewers={"rev.slow": Reviewer()})
    return PluginRegistration(extensions=extensions)
"""


@pytest.mark.parametrize(
    ("verdict", "change", "unattended", "expected"),
    [
        ("ask", "full_auto", False, "write"),
        ("ask", "full_auto", True, "write"),
        ("ask", "deny", False, "permission_denied"),
        ("ask", "deny", True, "permission_denied"),
        ("ask", "review", False, "wait"),
        ("ask", "review", True, "approval_unattended_declined"),
        ("ask", "ask", True, "approval_unattended_declined"),
        ("allow", "ask", True, "approval_unattended_declined"),
        ("allow", "workspace", False, "workspace_changed"),
        ("ask", "workspace", False, "workspace_changed"),
        ("timeout", "full_auto", False, "write"),
        ("error", "deny", True, "permission_denied"),
    ],
)
async def test_review_settles_against_current_requirement(
    tmp_path, gate, verdict, change, unattended, expected
):
    home, a, b = tmp_path / "home", tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    gate.verdict = verdict
    pkg = _install_plugin(tmp_path, "delayed", _REVIEW_PLUGIN)
    permissions = RuntimeSettingsResolver(home)
    permissions.update_permissions(
        reviewer_id="rev.slow", timeout_seconds=0.2 if verdict == "timeout" else 5.0
    )
    provider = Script(
        [call("Write", {"path": "w", "content": "ok"}), ProviderStreamEvent("done")], reply("done")
    )
    async with build_engine(home, providers={"default": lambda _: provider}) as engine:
        await engine.plugins.install(pkg, "delayed")
        await engine.plugins.configure("delayed", enabled=True)
        sid = await session(
            engine, "Write.", workspace=str(a), approval_mode="review", unattended=unattended
        )
        task = await _pending_run(engine, gate)
        if change == "deny":
            permissions.update_permissions(tool_policy=("ouro.host/tools/Write", "deny"))
        elif change == "workspace":
            engine.sessions.update_meta(sid, {"workspace": str(b)})
        elif change != "review":
            engine.sessions.update_meta(sid, {"approval_mode": change})
        if verdict != "timeout":
            gate.release.set()
        run = await asyncio.wait_for(task, timeout=5)
        assert gate.calls == 1
        assert not (b / "w").exists()
        if expected == "wait":
            assert run.suspend_reason == "approval"
            [pending] = engine.sessions.query.get_active_tool_batch(sid, run.run_id).latest
            assert pending.interaction == {
                "review": {"reviewer_id": "rev.slow", "reason": "I need to check."}
            }
            engine.sessions.update_meta(sid, {"approval_mode": "full_auto", "unattended": True})
            [still] = engine.sessions.query.get_active_tool_batch(sid, run.run_id).latest
            assert still.status == "waiting_approval" and still.wait_id == pending.wait_id
            assert not (a / "w").exists()
            done = await _answer(engine, sid, run, {"approved": False, "reason": "no"})
            assert done.status == "completed"
            return

        assert run.status == "completed", run.error
        last = _last_call(engine, sid, run)
        if expected == "write":
            assert (a / "w").read_text(encoding="utf-8") == "ok"
            assert "review" not in (last.interaction or {})
            assert (last.interaction or {}).get("approval") is None
        else:
            assert last.host["error_code"] == expected
            assert not (a / "w").exists()
            error = _receipts(engine, sid)[0]["result"]["error"]
            assert ("I need to check." in error) == (change == "review")
            assert "Looks safe." not in error and "TOKEN_123" not in error


async def test_session_allow_is_local_persistent_and_subordinate_to_deny(tmp_path):
    home = tmp_path / "home"
    identity = "ouro.host/tools/Write"
    settings = RuntimeSettingsResolver(home)
    settings.update_permissions(tool_policy=(identity, "ask"))

    def write(name):
        return [call("Write", {"path": name, "content": name}), ProviderStreamEvent("done")]

    provider = Script(
        write("one"),
        reply("done"),
        write("two"),
        reply("done"),
        write("blocked"),
        reply("done"),
        write("again"),
        reply("done"),
    )
    providers = {"default": lambda _: provider}
    async with build_engine(home, providers=providers) as engine:
        sid = await session(engine, "start", workspace=str(tmp_path), approval_mode="review")
        run = await engine.serve_one()
        assert run.suspend_reason == "approval"
        for bad in (
            {"approved": False, "for_session": True},
            {"approved": True, "for_session": "yes"},
            {"approved": True, "for_session": True, "arguments": {}},
        ):
            with pytest.raises(ConflictError):
                await _answer(engine, sid, run, bad)
        done = await _answer(engine, sid, run, {"approved": True, "for_session": True})
        assert done.status == "completed"
        assert (tmp_path / "one").exists()

    async with build_engine(home, providers=providers) as engine:
        [grant] = engine.sessions.get(sid).tool_grants
        assert grant.identity == identity
        engine.sessions.update_meta(sid, {"approval_mode": "ask"})
        await engine.sessions.enqueue(sid, QueuedInput({"text": "next"}))
        assert (await engine.serve_one()).status == "completed"
        assert (tmp_path / "two").exists()
        settings.update_permissions(tool_policy=(identity, "deny"))
        await engine.sessions.enqueue(sid, QueuedInput({"text": "deny"}))
        blocked = await engine.serve_one()
        assert _last_call(engine, sid, blocked).host["error_code"] == "permission_denied"
        assert not (tmp_path / "blocked").exists()
        with engine.sessions.query.export_session_bundle(sid) as bundle:
            async with build_engine(tmp_path / "other") as other:
                other.sessions.query.import_session_bundle(bundle)
                assert not other.sessions.get(sid).tool_grants
        for kind in ("branch", "side"):
            derived, _ = engine.sessions.fork(SessionFork(sid, None, kind))
            assert not derived.tool_grants
        settings.update_permissions(tool_policy=(identity, "ask"))
        engine.sessions.update_meta(sid, {"workspace": str(home)})
        engine.sessions.update_meta(sid, {"workspace": str(tmp_path)})
        assert not engine.sessions.get(sid).tool_grants
        await engine.sessions.enqueue(sid, QueuedInput({"text": "ask again"}))
        again = await engine.serve_one()
        assert again.suspend_reason == "approval"
        assert not (tmp_path / "again").exists()


async def test_child_cannot_grant_session_permission_for_itself_or_parent(tmp_path):
    provider = Script(
        [
            call("SpawnAgent", {"agent_id": "general", "execution_mode": "sync", "task": "Test."}),
            ProviderStreamEvent("done"),
        ],
        [call("Write", {"path": "child", "content": "no"}), ProviderStreamEvent("done")],
        reply("done"),
        reply("done"),
    )
    async with build_engine(tmp_path / "home", providers={"default": lambda _: provider}) as engine:
        parent = await session(engine, "Delegate", workspace=str(tmp_path))
        assert (await engine.serve_one()).suspend_reason == "child_wait"
        child = await engine.serve_one()
        assert child.suspend_reason == "approval"
        with pytest.raises(ConflictError):
            await _answer(engine, child.session_id, child, {"approved": True, "for_session": True})
        assert not engine.sessions.get(parent).tool_grants
        assert not engine.sessions.get(child.session_id).tool_grants
        await _answer(engine, child.session_id, child, {"approved": False})
        assert not (tmp_path / "child").exists()
