import asyncio
from collections import Counter
from contextlib import closing

import pytest

from ouro.bootstrap import build_engine
from ouro.config.agents import AgentDefinitionsConfigManager, AgentRuntimeConfig
from ouro.config.runtime import RuntimeSettingsResolver
from ouro.kernel.delegation import SpawnPolicy
from ouro.kernel.ports.provider import ProviderStreamEvent
from ouro.mcp.models import MCPRemoteTool
from tests.app.support import Script
from tests.app.test_engine import call, reply
from tests.app.test_engine_extensions import session
from tests.concurrency import wait_until
from tests.mcp.test_manager import FakeFactory, FakeSession


async def test_tool_groups_use_live_mode_and_limit_without_restarting(tmp_path, monkeypatch):
    config = RuntimeSettingsResolver(tmp_path)
    provider = Script()
    (tmp_path / "input.txt").write_text("data")
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        runtime = engine.runs.pipeline.tools.runtime
        invoke = runtime._invoke

        async def read(session, tool, record, answer):
            # A larger group must also be able to run concurrently on the existing executor.
            if record.batch_id not in barriers:
                barriers[record.batch_id] = asyncio.Barrier(sizes[len(barriers)])
            await barriers[record.batch_id].wait()
            return await invoke(session, tool, record, answer)

        monkeypatch.setattr(runtime, "_invoke", read)
        for mode, limit, sizes in (
            ("parallel", 2, [2, 1]),
            ("parallel", 3, [3]),
            ("sequential", 3, [1, 1, 1]),
        ):
            config.update_tool_execution(mode=mode, max_concurrency=limit)
            barriers = {}
            calls = [call("Read", {"path": "input.txt"}, i) for i in range(3)]
            provider.rounds.extend([[*calls, ProviderStreamEvent("done")], reply("Done.")])
            sid = await session(engine, "Read.", workspace=str(tmp_path), approval_mode="full_auto")
            async with asyncio.timeout(8):
                run = await engine.serve_one()
            assert run.status == "completed", run.error
            assert len(barriers) == len(sizes)
            results = [
                m.content[0]
                for m in engine.sessions.query.list_messages(sid).messages
                if m.role == "tool_result"
            ]
            assert all(not result["is_error"] for result in results)
            assert list(Counter(result["batch_id"] for result in results).values()) == sizes


async def connect_mcp(engine, tmp_path, source, **options):
    config = {"command": "fake-docs", "reconnect_backoff_seconds": 0.01, **options}
    if source == "direct":
        mcp = engine.settings.mcp
        saved = await mcp.save(None, {"name": "docs", **config})
        server_id = saved["server_id"]
        assert (await mcp.control(server_id, "start"))["status"] == "connected"
        return server_id

    package = tmp_path / "remote"
    package.mkdir()
    (package / "plugin.py").write_text(
        "from ouro.sdk.plugins import Capabilities, MCP, PluginRegistration\n"
        "def register(ctx):\n"
        f"    return PluginRegistration(Capabilities(mcp=(MCP('docs', {config!r}),)))\n",
        encoding="utf-8",
    )
    await engine.plugins.install(package, "remote")
    await engine.plugins.configure("remote", enabled=True)
    return "remote-docs"


def mcp_names(engine):
    with closing(engine.snapshot()) as snapshot:
        return {name for name, tool in snapshot.tools.items() if tool.source == "mcp"}


@pytest.mark.parametrize("dynamic", [False, True])
async def test_hidden_spawn_agent_remains_reserved_for_the_host(tmp_path, dynamic):
    source = tmp_path / "sample"
    source.mkdir()
    contribution = "dynamic_tools=lambda: (tool,)" if dynamic else "tools=(tool,)"
    (source / "plugin.py").write_text(
        "from ouro.sdk.plugins import Capabilities, PluginRegistration, Result, Tool\n"
        "def register(ctx):\n"
        "    async def invoke(call): return Result('plugin')\n"
        "    tool = Tool('SpawnAgent', 'Example', invoke)\n"
        f"    return PluginRegistration(Capabilities({contribution}))\n",
        encoding="utf-8",
    )
    async with build_engine(tmp_path, agents={}) as engine:
        await engine.plugins.install(source, "sample")
        with pytest.raises(ValueError, match="reserved for OURO Agent control"):
            await engine.plugins.configure("sample", enabled=True)
        assert not engine.plugins.host.configuration("sample")["enabled"]
        with closing(engine.snapshot()) as snapshot:
            assert "SpawnAgent" not in snapshot.tools
            assert snapshot.tool_runtime("SpawnAgent") is None
            assert snapshot.tool_runtime("SendAgentMessage") is not None
            assert snapshot.tool_runtime("InterruptAgent") is not None


@pytest.mark.parametrize("mode", ["plan", "child"])
async def test_read_only_restrictions_require_local_mcp_authority(tmp_path, monkeypatch, mode):
    server = FakeSession(
        tools=[
            MCPRemoteTool(name=name, annotations={"readOnlyHint": True})
            for name in ("hinted", "trusted")
        ]
    )
    factory = FakeFactory(server)
    monkeypatch.setattr("ouro.mcp.manager._default_client_factory", lambda: factory)
    provider = Script()
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        AgentDefinitionsConfigManager(tmp_path).update_runtime(
            AgentRuntimeConfig(spawn_policy=SpawnPolicy(allow_write=False))
        )
        server_id = await connect_mcp(
            engine, tmp_path, "direct", tool_effect_overrides={"trusted": "read_only"}
        )
        hinted, trusted = f"{server_id}__hinted", f"{server_id}__trusted"
        sid = await session(engine, "Inspect.", approval_mode="full_auto")
        if mode == "plan":
            await engine.plugins.command(sid, "plan", "on")
            provider.rounds.extend(
                [
                    [call(hinted), ProviderStreamEvent("done")],
                    [call(trusted), ProviderStreamEvent("done")],
                    reply("Done."),
                ]
            )
            run = await engine.serve_one()
            assert run.status == "completed", run.error
            assert server.calls == [("trusted", {})]
        else:
            args = {"agent_id": "general", "execution_mode": "sync", "task": "Inspect."}
            provider.rounds.extend(
                [
                    [call("SpawnAgent", args), ProviderStreamEvent("done")],
                    reply("Inspected."),
                    reply("Done."),
                ]
            )
            assert (await engine.serve_one()).suspend_reason == "child_wait"
            child = await engine.serve_one()
            assert child.status == "completed", child.error
            [request] = [
                r for r in provider.requests if r.header.context["session_id"] == child.session_id
            ]
            names = {tool.name for tool in request.tools}
            assert trusted in names and hinted not in names


@pytest.mark.parametrize("source", ["direct", "plugin"])
async def test_mcp_refresh_replaces_model_tools_and_dispatches_calls(tmp_path, monkeypatch, source):
    server = FakeSession(tools=[MCPRemoteTool(name="read")])
    factory = FakeFactory(server)
    monkeypatch.setattr("ouro.mcp.manager._default_client_factory", lambda: factory)
    provider = Script()
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        server_id = await connect_mcp(engine, tmp_path, source)
        read, search = f"{server_id}__read", f"{server_id}__search"
        with closing(engine.snapshot()) as previous:
            assert read in previous.tools
            server.tools = [MCPRemoteTool(name="search")]
            factory.tools_changed()
            await wait_until(lambda: mcp_names(engine) == {search}, description="new MCP catalog")
            assert read in previous.tools and search not in previous.tools

        provider.rounds.extend([[call(search, {}), ProviderStreamEvent("done")], reply("Done.")])
        await session(engine, "Search.", approval_mode="full_auto")
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        names = {t.name for t in provider.requests[0].tools}
        assert search in names and read not in names
        assert server.calls == [("search", {})]

        server.tools = []
        factory.tools_changed()
        await wait_until(lambda: not mcp_names(engine), description="empty MCP catalog")


async def test_plugin_mcp_withdraws_and_rediscovers_tools_on_reconnect(tmp_path, monkeypatch):
    ready = asyncio.Event()
    factory = FakeFactory(
        FakeSession(tools=[MCPRemoteTool(name="read")]),
        FakeSession(tools=[MCPRemoteTool(name="lookup")], initialize_gate=ready),
    )
    monkeypatch.setattr("ouro.mcp.manager._default_client_factory", lambda: factory)
    async with build_engine(tmp_path) as engine:
        server_id = await connect_mcp(engine, tmp_path, "plugin")

        def contributions():
            plugin = next(p for p in engine.plugins.installed() if p["name"] == "remote")
            return plugin["contributions"]["tools"]

        assert contributions() == [f"{server_id}__read"]
        factory.connection_lost("offline")
        await wait_until(lambda: factory.open_count == 2, description="MCP reconnect started")
        assert contributions() == []
        assert not mcp_names(engine)
        ready.set()
        lookup = f"{server_id}__lookup"
        await wait_until(lambda: mcp_names(engine) == {lookup}, description="reconnected tools")
        assert contributions() == [lookup]
        await engine.plugins.configure("remote", enabled=False)
        assert not mcp_names(engine)


def package(tmp_path, *, approval=False):
    source = tmp_path / "discovery"
    source.mkdir()
    (source / "plugin.py").write_text(
        """from ouro.sdk.plugins import Capabilities, Command, PluginRegistration, Result, Tool


def register(ctx):
    choice = ctx.data_dir / "field"
    def tools():
        field = choice.read_text() if choice.exists() else "query"
        if field=="broken": raise ValueError("inventory offline")
        async def handle(call):
            (ctx.data_dir / "executed").touch()
            return Result(field + ":" + call.arguments[field])
        schema = {"type": "object", "properties": {field: {"type": "string"}}, "required": [field]}
        return (Tool("Search", "Search records.", handle, parameters=schema, effect=EFFECT),)
    async def refresh(session, argument):
        choice.write_text(argument)
        ctx.invalidate_tools()
        return Result("Updated.")
    return PluginRegistration(Capabilities(
        commands=(Command("refresh", "Refresh the search field.", refresh),), dynamic_tools=tools
    ))
""".replace("EFFECT", repr("state_changing" if approval else "read_only")),
        encoding="utf-8",
    )
    return source


async def test_native_refresh_does_not_rediscover_plugin_tools(tmp_path, monkeypatch):
    factory = FakeFactory(FakeSession(tools=[MCPRemoteTool(name="read")]))
    monkeypatch.setattr("ouro.mcp.manager._default_client_factory", lambda: factory)
    async with build_engine(tmp_path) as engine:
        await engine.plugins.install(package(tmp_path), "discovery")
        await engine.plugins.configure("discovery", enabled=True)
        with closing(engine.snapshot()) as first:
            assert first.tools["Search"].parameters_schema["required"] == ["query"]
            assert "SpawnAgent" in first.tools
            # Only the plugin's refresh command should publish the new field.
            data = tmp_path / "extensions" / "data" / "discovery"
            (data / "field").write_text("topic")
            policy = SpawnPolicy(allowed_agent_id_patterns=("unavailable",))
            AgentDefinitionsConfigManager(tmp_path).update_runtime(
                AgentRuntimeConfig(spawn_policy=policy)
            )
            server_id = await connect_mcp(engine, tmp_path, "direct")
            with closing(engine.snapshot()) as current:
                assert "SpawnAgent" not in current.tools
                assert f"{server_id}__read" in current.tools
                assert current.tools["Search"].parameters_schema["required"] == ["query"]
            assert "SpawnAgent" in first.tools and f"{server_id}__read" not in first.tools
        sid = await session(engine, "Discover")
        await engine.plugins.command(sid, "refresh", "topic")
        with closing(engine.snapshot()) as updated:
            assert updated.tools["Search"].parameters_schema["required"] == ["topic"]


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
        [call("Search", {"query": "first"}), ProviderStreamEvent("done")],
        [call("Search", {"topic": "second"}), ProviderStreamEvent("done")],
        reply("Done."),
    )
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        await engine.plugins.install(package(tmp_path), "discovery")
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
    provider = Script(
        [call("Search", {"query": "term"}), ProviderStreamEvent("done")], reply("Done.")
    )
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        await engine.plugins.install(package(tmp_path, approval=True), "discovery")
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


async def test_invalid_agent_settings_isolate_spawn_and_recover(tmp_path, caplog):
    async with build_engine(tmp_path) as engine:
        config = AgentDefinitionsConfigManager(tmp_path).file.path
        config.parent.mkdir(exist_ok=True)
        with closing(engine.snapshot()) as first, closing(engine.snapshot()) as second:
            assert first.tools is second.tools
            assert "SpawnAgent" in first.tools
            config.write_text("{", encoding="utf8")
            names = {tool["name"] for tool in engine.capabilities()["tools"]}
            assert "SpawnAgent" not in names and "Read" in names
            assert "Agent spawning unavailable" in caplog.text
            config.write_text("{}", encoding="utf8")
            assert "SpawnAgent" in {tool["name"] for tool in engine.capabilities()["tools"]}


async def test_live_user_mcp_conflict_preserves_plugin_and_other_tools(
    tmp_path, monkeypatch, caplog
):
    server = FakeSession(tools=[])
    factory = FakeFactory(server)
    monkeypatch.setattr("ouro.mcp.manager._default_client_factory", lambda: factory)
    async with build_engine(tmp_path) as engine:
        server_id = await connect_mcp(engine, tmp_path, "direct")
        name = f"{server_id}__read"
        source = tmp_path / "sample"
        source.mkdir()
        (source / "plugin.py").write_text(
            f"""
from ouro.sdk.plugins import Capabilities, PluginRegistration, Result, StandaloneCommand, Tool
def register(ctx):
    async def invoke(call): return Result('plugin')
    async def status(ctx, argument): return Result('ok', notice='ready')
    tool=Tool('{name}', 'Example', invoke)
    command=StandaloneCommand('check','Help',status)
    return PluginRegistration(Capabilities(tools=(tool,),commands=(command,)))
""",
            encoding="utf8",
        )
        await engine.plugins.install(source, "sample")
        await engine.plugins.configure("sample", enabled=True)
        server.tools = [MCPRemoteTool(name="read"), MCPRemoteTool(name="search")]
        factory.tools_changed()
        await wait_until(
            lambda: f"{server_id}__search" in mcp_names(engine), description="unrelated MCP tool"
        )
        assert "conflicting user MCP tool" in caplog.text
        with closing(engine.snapshot()) as snapshot:
            assert snapshot.tools[name].owner_id == "sample"
        assert (await engine.plugins.command(None, "check"))["notice"] == "ready"
        await engine.plugins.configure("sample", enabled=False)
        assert name in mcp_names(engine)


async def test_dynamic_failure_is_isolated_until_the_next_refresh(tmp_path, caplog):
    async with build_engine(tmp_path) as engine:
        await engine.plugins.install(package(tmp_path), "discovery")
        await engine.plugins.configure("discovery", enabled=True)
        sid = await session(engine, "Inventory")
        await engine.plugins.command(sid, "refresh", "broken")
        for _ in range(2):
            engine.capabilities()
            with closing(engine.snapshot()) as current:
                assert "Read" in current.tools and "Search" not in current.tools
        assert caplog.text.count("Ignoring invalid dynamic tools from discovery") == 1
        await engine.plugins.command(sid, "refresh", "topic")
        with closing(engine.snapshot()) as current:
            assert current.tools["Search"].parameters_schema["required"] == ["topic"]


async def test_plugin_mcp_reconnect_conflict_keeps_static_tools(tmp_path, monkeypatch, caplog):
    factory = FakeFactory(
        FakeSession(tools=[MCPRemoteTool(name="read")]),
        FakeSession(tools=[MCPRemoteTool(name="lookup")]),
    )
    monkeypatch.setattr("ouro.mcp.manager._default_client_factory", lambda: factory)
    async with build_engine(tmp_path) as engine:
        await connect_mcp(engine, tmp_path, "plugin")
        source = tmp_path / "static"
        source.mkdir()
        (source / "plugin.py").write_text(
            """from ouro.sdk.plugins import *
def register(ctx):
    async def run(call):return Result('ok')
    tool=Tool('remote-docs__lookup','Lookup.',run,effect='read_only')
    return PluginRegistration(Capabilities(tools=(tool,)))
""",
            encoding="utf8",
        )
        await engine.plugins.install(source, "other")
        await engine.plugins.configure("other", enabled=True)
        factory.connection_lost("offline")

        def conflicted():
            engine.capabilities()
            return "Ignoring invalid MCP tools from remote" in caplog.text

        await wait_until(conflicted, description="conflicting MCP inventory")
        engine.capabilities()
        assert caplog.text.count("Ignoring invalid MCP tools from remote") == 1
        with closing(engine.snapshot()) as snapshot:
            assert snapshot.tools["remote-docs__lookup"].owner_id == "other"
            assert "Read" in snapshot.tools


async def test_failed_publish_preserves_pending_dynamic_tool_refresh(tmp_path):
    async with build_engine(tmp_path) as engine:
        await engine.plugins.install(package(tmp_path), "discovery")
        await engine.plugins.configure("discovery", enabled=True)
        bad = tmp_path / "bad"
        bad.mkdir()
        (bad / "plugin.py").write_text(
            "from ouro.sdk.plugins import *\n"
            "def register(ctx):\n"
            "    async def run(call): return Result('dup')\n"
            "    return PluginRegistration(Capabilities(tools=(Tool('Read', 'Dup', run),)))\n",
            encoding="utf8",
        )
        await engine.plugins.install(bad, "bad")
        sid = await session(engine, "Discover")
        await engine.plugins.command(sid, "refresh", "topic")
        with pytest.raises(ValueError, match="duplicate contribution"):
            await engine.plugins.configure("bad", enabled=True)
        with closing(engine.snapshot()) as updated:
            assert updated.tools["Search"].parameters_schema["required"] == ["topic"]
