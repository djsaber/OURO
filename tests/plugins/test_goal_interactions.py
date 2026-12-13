import pytest

from ouro.bootstrap import build_engine
from ouro.kernel.errors import ConflictError
from ouro.kernel.session import SessionFork, SessionMeta, SessionUiMeta
from tests.app.support import Script, reply


async def test_pause_resume_and_cancel_preserve_exact_pending_batch_across_restart(tmp_path):
    async with build_engine(tmp_path) as engine:
        sid = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        created = await engine.plugins.command(sid, "goal", "Inspect changes")
        await engine.plugins.command(sid, "goal", "pause")
        assert not engine.sessions.query.list_queued_inputs(sid)
    async with build_engine(tmp_path) as engine:
        await engine.plugins.command(sid, "goal", "resume")
        pending = engine.sessions.query.list_queued_inputs(sid)
        assert [q.input_id for q in pending] == created["input_ids"]
        await engine.plugins.command(sid, "goal", "cancel")
        assert not engine.sessions.query.list_queued_inputs(sid)
        assert not engine.sessions.get(sid).modes.modes


async def test_plan_conflict_rejects_goal_and_its_input_together(tmp_path):
    async with build_engine(tmp_path) as engine:
        sid = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        await engine.plugins.command(sid, "plan", "on")
        with pytest.raises(ConflictError):
            await engine.plugins.command(sid, "goal", "Review")
        assert not engine.sessions.query.list_queued_inputs(sid)
        assert [mode.mode_id for mode in engine.sessions.get(sid).modes.modes] == ["plan"]


async def test_automatic_empty_work_pauses_and_branch_resets_goal_context(tmp_path):
    provider = Script(reply("Starting"), reply("No tools"))
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        sid = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        await engine.plugins.command(sid, "goal", "Review")
        for _ in range(2):
            assert (await engine.serve_one()).status == "completed"
        status = await engine.plugins.command(sid, "goal", "status")
        assert status["data"]["goal"]["status"] == "paused"
        assert not engine.sessions.query.list_queued_inputs(sid)
        history = engine.sessions.query.list_messages(sid).messages
        assert sum(m.meta.get("semantic_tag") == "goal-context" for m in history) == 1
        assert [m.text for m in history if m.role == "user"] == ["Review"]
        branch, _ = engine.sessions.fork(SessionFork(sid, None))
        assert not branch.modes.modes
        assert all(
            m.meta.get("semantic_tag") != "goal-context"
            for m in engine.sessions.query.list_messages(branch.meta.session_id).messages
        )
