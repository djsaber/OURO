"""Effective tool permissions at invocation and approval boundaries."""

from ouro.bootstrap import build_engine
from ouro.config.runtime import RuntimeSettingsResolver
from tests.app.support import Script
from tests.app.test_engine import call, reply
from tests.app.test_engine_extensions import measured, session


async def test_write_checks_current_permission_after_approval_and_before_execution(tmp_path):
    path = tmp_path / "example.txt"
    write = call("Write", {"path": str(path), "content": "written"})
    provider = Script(measured(write), reply("denied"), measured(write), reply("saved"))
    async with build_engine(tmp_path / "home", providers={"default": lambda _: provider}) as engine:
        config = RuntimeSettingsResolver(tmp_path / "home")
        config.update_permissions(tool_policy=("ouro.host/tools/Write", "ask"))
        sid = await session(engine, "Save.")
        run = await engine.serve_one()
        assert run.suspend_reason == "approval" and not path.exists()
        batch = engine.sessions.query.get_active_tool_batch(sid, run.run_id)
        [pending] = batch.calls
        config.update_permissions(tool_policy=("ouro.host/tools/Write", "deny"))
        await engine.answer_call(
            sid,
            run.run_id,
            pending.batch_id,
            pending.tool_call_id,
            pending.attempt,
            {"approved": True},
            wait_id=pending.wait_id,
        )
        assert not path.exists()
        messages = engine.sessions.query.list_messages(sid).messages
        assert "permission denied" in str(
            next(m.content for m in messages if m.role == "tool_result")
        )
        config.update_permissions(tool_policy=("ouro.host/tools/Write", "allow"))
        await session(engine, "Save.")
        assert (await engine.serve_one()).status == "completed"
        assert path.read_text() == "written"
