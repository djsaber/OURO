import asyncio

import pytest

from ouro.bootstrap import build_engine
from ouro.kernel.ports.provider import StreamChunk
from tests.app.support import Script
from tests.app.test_engine import call, reply
from tests.app.test_engine_extensions import session


def package(tmp_path, *, approval=False):
    source = tmp_path / "discovery"
    source.mkdir()
    (source / "plugin.py").write_text(
        """from ouro.sdk.plugins import Capabilities, Command, PluginRegistration, Result, Tool


def register(ctx):
    choice = ctx.data_dir / "field"
    def tools():
        field = choice.read_text() if choice.exists() else "query"
        async def handle(call):
            (ctx.data_dir / "executed").touch()
            return Result(field + ":" + call.arguments[field])
        schema = {"type": "object", "properties": {field: {"type": "string"}}, "required": [field]}
        return (Tool("Search", "Search records.", handle, schema, permission=PERMISSION),)
    async def refresh(session, argument):
        choice.write_text(argument)
        ctx.invalidate_tools()
        return Result("Updated.")
    return PluginRegistration(Capabilities(
        commands=(Command("refresh", "Refresh the search field.", refresh),), dynamic_tools=tools
    ))
""".replace("PERMISSION", repr("approval" if approval else "auto")),
        encoding="utf-8",
    )
    return source


async def test_model_decision_keeps_its_handler_while_another_window_refreshes_tools(tmp_path):
    requested, release = asyncio.Event(), asyncio.Event()

    class Paused(Script):
        async def stream(self, request):
            if not self.requests:
                requested.set()
                await release.wait()
            async for event in super().stream(request):
                yield event

    provider = Paused(
        [call("Search", {"query": "first"}), StreamChunk("done")],
        [call("Search", {"topic": "second"}), StreamChunk("done")],
        reply("Done."),
    )
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        engine.plugins.install(package(tmp_path), "discovery")
        await engine.plugins.configure("discovery", enabled=True)
        sid = await session(engine, "Search twice.")
        async with asyncio.TaskGroup() as group:
            work = group.create_task(engine.serve_one())
            try:
                await asyncio.wait_for(requested.wait(), 5)
                await engine.plugins.command(sid, "refresh", "topic")
            finally:
                release.set()
        assert work.result().status == "completed", work.result().error
        definitions = [
            next(t for t in req.tools if t.name == "Search") for req in provider.requests
        ]
        assert [tool.parameters_schema["required"] for tool in definitions] == [
            ["query"],
            ["topic"],
            ["topic"],
        ]
        frames = [
            m for m in engine.sessions.query.list_messages(sid).messages if m.role == "tool_result"
        ]
        assert [m.content[0]["result"]["content"] for m in frames] == [
            "query:first",
            "topic:second",
        ]


@pytest.mark.parametrize("changed", [False, True])
async def test_cold_approval_checks_the_actual_arguments_against_the_current_tool(
    tmp_path, changed
):
    provider = Script([call("Search", {"query": "term"}), StreamChunk("done")], reply("Done."))
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        engine.plugins.install(package(tmp_path, approval=True), "discovery")
        await engine.plugins.configure("discovery", enabled=True)
        sid = await session(engine, "Search.")
        waiting = await engine.serve_one()
        assert waiting.suspend_reason == "approval"
        [pending] = engine.sessions.query.get_active_tool_batch(sid, waiting.run_id).calls
        if changed:
            await engine.plugins.command(sid, "refresh", "topic")
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        settled = await engine.answer_call(
            sid,
            waiting.run_id,
            pending.batch_id,
            pending.tool_call_id,
            pending.attempt,
            {"approved": True},
            wait_id=pending.wait_id,
        )
        assert settled.status == "completed", settled.error
        [frame] = [
            m for m in engine.sessions.query.list_messages(sid).messages if m.role == "tool_result"
        ]
        assert frame.content[0]["is_error"] == changed
        assert (tmp_path / "extensions/data/discovery/executed").exists() == (not changed)
        if changed:
            assert "topic" in frame.content[0]["result"]["error"]
        else:
            assert frame.content[0]["result"]["content"] == "query:term"
