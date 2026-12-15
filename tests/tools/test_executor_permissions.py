"""Effective tool permissions at invocation and approval boundaries."""

from contextlib import closing
from dataclasses import replace

import pytest

from ouro.bootstrap import build_engine
from ouro.config.permissions import PermissionConfigManager
from ouro.kernel.session import SessionMeta, SessionUiMeta
from ouro.kernel.tool import ToolCallRecord, ToolDefinition
from tests.app.support import Script
from tests.app.test_engine import call, reply
from tests.app.test_engine_extensions import measured, session


def test_tool_controlled_permission_rejects_approval_mode():
    with pytest.raises(ValueError, match="tool-controlled permission must be auto or deny"):
        ToolDefinition("Control", "Control", permission_mode="approval", permission_control="tool")


@pytest.mark.parametrize("mode", ["auto", "approval", "deny", "inherit"])
async def test_live_session_permission_combines_host_overrides_and_tool_ownership(tmp_path, mode):
    config = PermissionConfigManager(tmp_path)
    async with build_engine(tmp_path) as engine:
        current = engine.sessions.create(SessionMeta(approval_mode=mode), SessionUiMeta())
        permission = engine.agents.permission
        for source in ("builtin", "extension", "mcp"):
            tool = ToolDefinition(
                "Inspect", "Inspect", permission_mode="approval", source=source, owner_id="example"
            )
            assert permission(current, tool) == ("approval" if mode == "inherit" else mode)
            config.set_plugin_mode("example", "deny")
            assert permission(current, tool) == "deny"
            config.set_tool_mode("Inspect", "auto")
            assert permission(current, tool) == ("auto" if mode == "inherit" else mode)
            config.set_tool_mode("Inspect", "deny")
            assert permission(current, tool) == "deny"
            for declared in ("auto", "deny"):
                controlled = replace(tool, permission_control="tool", permission_mode=declared)
                assert permission(current, controlled) == declared
            config.clear_tool_mode("Inspect")
            config.clear_plugin_mode("example")


async def test_write_checks_current_permission_after_approval_and_before_execution(tmp_path):
    path = tmp_path / "example.txt"
    write = call("Write", {"path": str(path), "content": "written"})
    provider = Script(measured(write), reply("denied"), measured(write), reply("saved"))
    async with build_engine(tmp_path / "home", providers={"default": lambda _: provider}) as engine:
        config = PermissionConfigManager(tmp_path / "home")
        config.set_tool_mode("Write", "approval")
        sid = await session(engine, "Save.")
        run = await engine.serve_one()
        assert run.suspend_reason == "approval" and not path.exists()
        batch = engine.sessions.query.get_active_tool_batch(sid, run.run_id)
        [pending] = batch.calls
        config.set_tool_mode("Write", "deny")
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
        config.set_tool_mode("Write", "auto")
        await session(engine, "Save.")
        assert (await engine.serve_one()).status == "completed"
        assert path.read_text() == "written"


async def test_approval_requires_the_live_extension_binding(tmp_path):
    package = tmp_path / "package"
    package.mkdir()
    module = """from ouro.sdk.plugins import Capabilities, PluginRegistration, Tool, Result
async def execute(call):
    return Result("done")
def register(ctx):
    return PluginRegistration(Capabilities(tools=(Tool("Inspect", "Inspect", execute),)))
"""
    (package / "plugin.py").write_text(module)
    async with build_engine(tmp_path / "home") as engine:
        host = engine.plugins.host
        host.install(package, "example")
        await engine.plugins.configure("example", enabled=True)
        state = engine.sessions.create(SessionMeta(), SessionUiMeta())
        with closing(host.snapshot()) as old:
            definition = old.tools["Inspect"]
            pending = ToolCallRecord("batch", "one", 0, definition.name)
            runtime = old.tool_runtime(pending.tool_name)
            assert runtime.permission(state, pending, definition) != "deny"
            await engine.plugins.configure("example", enabled=False)
            assert runtime.permission(state, pending, definition) == "deny"
