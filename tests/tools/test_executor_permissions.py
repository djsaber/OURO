"""Effective tool permissions at invocation and approval boundaries."""

from contextlib import closing

import pytest

from ouro.bootstrap import build_engine
from ouro.config.permissions import PermissionConfigManager
from ouro.kernel.session import SessionMeta, SessionUiMeta
from ouro.kernel.tool import ToolCallRecord, ToolDefinition
from tests.app.support import Script
from tests.app.test_engine import call, reply
from tests.app.test_engine_extensions import measured, session


@pytest.mark.parametrize("mode", ["ask", "review", "full_auto"])
async def test_live_session_authorization_combines_host_overrides_and_tool_ownership(
    tmp_path, mode
):
    config = PermissionConfigManager(tmp_path)
    async with build_engine(tmp_path) as engine:
        current = engine.sessions.create(SessionMeta(approval_mode=mode), SessionUiMeta())
        authorize = engine.agents.config.requirement
        tool = ToolDefinition(
            "Inspect",
            "Inspect",
            source="extension",
            owner_id="example",
            identity="example:Inspect",
            effect="state_changing",
        )
        expected_default = {"ask": "ask", "review": "review", "full_auto": "allow"}[mode]
        assert authorize(current, tool) == expected_default
        config.set_plugin_policy("example", "deny")
        assert authorize(current, tool) == "deny"
        # Tool allow cannot override owning plugin deny.
        config.set_tool_policy("example:Inspect", "allow")
        assert authorize(current, tool) == "deny"
        # Clearing plugin deny allows tool allow to take effect across all modes.
        config.clear_plugin_policy("example")
        assert authorize(current, tool) == "allow"
        config.set_tool_policy("example:Inspect", "ask")
        assert authorize(current, tool) == ("allow" if mode == "full_auto" else "ask")
        config.set_tool_policy("example:Inspect", "deny")
        assert authorize(current, tool) == "deny"
        # Control tools follow explicit deny and ask overrides, bypassing default approval.
        control = ToolDefinition(
            "Control",
            "Control",
            source="extension",
            owner_id="example",
            identity="example:Control",
            effect="control",
        )
        assert authorize(current, control) == "allow"
        config.set_tool_policy("example:Control", "ask")
        assert authorize(current, control) == ("allow" if mode == "full_auto" else "ask")
        config.set_plugin_policy("example", "deny")
        assert authorize(current, control) == "deny"
        config.clear_tool_policy("example:Inspect")
        config.clear_tool_policy("example:Control")
        config.clear_plugin_policy("example")


async def test_write_checks_current_permission_after_approval_and_before_execution(tmp_path):
    path = tmp_path / "example.txt"
    write = call("Write", {"path": str(path), "content": "written"})
    provider = Script(measured(write), reply("denied"), measured(write), reply("saved"))
    async with build_engine(tmp_path / "home", providers={"default": lambda _: provider}) as engine:
        config = PermissionConfigManager(tmp_path / "home")
        config.set_tool_policy("ouro.host/tools/Write", "ask")
        sid = await session(engine, "Save.")
        run = await engine.serve_one()
        assert run.suspend_reason == "approval" and not path.exists()
        batch = engine.sessions.query.get_active_tool_batch(sid, run.run_id)
        [pending] = batch.calls
        config.set_tool_policy("ouro.host/tools/Write", "deny")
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
        config.set_tool_policy("ouro.host/tools/Write", "allow")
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
            resolved = runtime.authorize(state, pending, definition)
            assert resolved is not None and resolved.requirement != "deny"
            await engine.plugins.configure("example", enabled=False)
            assert runtime.authorize(state, pending, definition) is None
