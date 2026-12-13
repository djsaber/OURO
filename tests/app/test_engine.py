import asyncio
import json
import sys
from contextlib import closing
from pathlib import Path

import pytest

from ouro.bootstrap import build_engine
from ouro.kernel.errors import ConflictError
from ouro.kernel.ports.provider import StreamChunk
from ouro.kernel.schedule import TaskSchedule
from ouro.kernel.session import QueuedInput, SessionMeta, SessionUiMeta
from ouro.kernel.task import AgentTaskTarget
from ouro.kernel.tool import ToolCallRecord
from ouro.kernel.values import now

from .support import Script

EXAMPLES = Path(__file__).resolve().parents[2] / "examples" / "plugins"


async def install(engine, name):
    host = engine.plugins.host
    host.install(EXAMPLES / name, name)
    await host.configure(name, enabled=True)


def call(name, arguments=None, index=0):
    return StreamChunk(
        "tool_call_delta",
        detail={
            "index": index,
            "id_delta": f"call-{index}",
            "name_delta": name,
            "arguments_delta": json.dumps(arguments or {}),
        },
    )


def reply(text):
    return [StreamChunk("text_delta", text), StreamChunk("done")]


@pytest.mark.asyncio
async def test_goal_command_owns_start_batch_and_measured_budget(tmp_path):
    async with build_engine(tmp_path) as engine:
        await install(engine, "faux-provider")
        session = engine.sessions.create(SessionMeta(model_route="faux"), SessionUiMeta())
        sid = session.meta.session_id
        command = engine.plugins.command
        await command(sid, "goal", "--token-budget 5 Finish the tests")
        before = engine.sessions.query.list_queued_inputs(sid)
        assert len(before) == 2
        await command(sid, "goal", "pause")
        assert not engine.sessions.query.list_queued_inputs(sid)
        await command(sid, "goal", "resume")
        assert [q.input_id for q in engine.sessions.query.list_queued_inputs(sid)] == [
            q.input_id for q in before
        ]
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        state = (await command(sid, "goal", "status"))["data"]["goal"]
        assert (state["status"], state["tokens_used"]) == ("budget_exhausted", 5)
        messages = engine.sessions.query.list_messages(sid).messages
        assert [(m.role, m.meta.get("semantic_tag")) for m in messages[:2]] == [
            ("harness", "goal-create"),
            ("user", None),
        ]
        assert messages[1].content == "Finish the tests"
        assert not engine.sessions.query.list_queued_inputs(sid)
    async with build_engine(tmp_path) as reopened:
        assert (await reopened.plugins.command(sid, "goal", "status"))["data"]["goal"] == state


@pytest.mark.asyncio
async def test_plan_review_releases_owned_wait_and_goal_conflict_is_atomic(tmp_path):
    provider = Script([call("ExitPlanMode"), StreamChunk("done")])
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        session = await engine.sessions.create_with_input(
            SessionMeta(workspace=str(tmp_path)),
            SessionUiMeta(),
            QueuedInput({"text": "Review the plan."}),
        )
        sid = session.meta.session_id
        plan = (await engine.plugins.command(sid, "plan"))["data"]["plan_path"]
        assert (await engine.plugins.command(sid, "plan"))["data"]["plan_path"] == plan
        Path(plan).parent.mkdir(parents=True, exist_ok=True)
        Path(plan).write_text("Test the plan.", encoding="utf-8")
        with pytest.raises(ConflictError):
            await engine.plugins.command(sid, "goal", "Start a goal")
        assert len(engine.sessions.query.list_queued_inputs(sid)) == 1
        waiting = await engine.serve_one()
        assert waiting.suspend_reason == "user_input", waiting
        assert plan in provider.requests[0].system_prompt
        assert "Workspace" in provider.requests[0].system_prompt
        await engine.plugins.command(sid, "plan", "off")
        ended = engine.sessions.query.get_run(sid, waiting.run_id)
        assert ended.termination_reason == "aborted"
        assert engine.sessions.get(sid).state.active_run_id is None


@pytest.mark.asyncio
async def test_dynamic_catalog_and_session_scoped_records(tmp_path):
    provider = Script([call("RecordData", {"title": "first"}), StreamChunk("done")], reply("saved"))
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        await install(engine, "dynamic-records")
        await install(engine, "inprocess-command")
        sid = (
            await engine.sessions.create_with_input(
                SessionMeta(), SessionUiMeta(), QueuedInput({"text": "Save a record."})
            )
        ).meta.session_id
        assert (await engine.plugins.command(sid, "hello", "test"))["content"] == "Hello, test!"
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        assert engine.sessions.get(sid).modes.modes[0].state == {"rows": [{"title": "first"}]}
        with closing(engine.plugins.host.snapshot()) as first:
            await engine.plugins.command(sid, "record-fields", "city,zip")
            with closing(engine.plugins.host.snapshot()) as second:
                assert first.tools["RecordData"].parameters_schema["required"] == ["title"]
                assert second.tools["RecordData"].parameters_schema["required"] == ["city", "zip"]
            await engine.plugins.command(sid, "record-fields", "off")
            with closing(engine.plugins.host.snapshot()) as third:
                assert "RecordData" not in third.tools


@pytest.mark.asyncio
async def test_durable_child_resume_and_authority_after_restart(tmp_path):
    provider = Script(
        [
            call(
                "SpawnAgent",
                {"agent_id": "general", "execution_mode": "sync", "task": "Find evidence"},
            ),
            StreamChunk("done"),
        ],
        reply("  Evidence found\nwith details.  "),
        reply("Parent final"),
    )
    providers = {"default": lambda _: provider}
    async with build_engine(tmp_path, providers=providers) as engine:
        sid = (
            await engine.sessions.create_with_input(
                SessionMeta(), SessionUiMeta(), QueuedInput({"text": "Delegate this."})
            )
        ).meta.session_id
        parent = await engine.serve_one()
        assert parent.suspend_reason == "child_wait", parent
        link = engine.agents.relations.list_delegations(sid)[0]
        assert link.parent_run_id == parent.run_id
        node = engine.agents.navigation(sid, parent.run_id, "call-0", link.parent_batch_id)
        assert node and node["session_id"] == link.child_session_id
        assert engine.agents.navigation(sid, parent.run_id, "call-0", "other-batch") is None
    async with build_engine(tmp_path, providers=providers) as engine:
        child = await asyncio.wait_for(engine.serve_one(), 3)
        assert child.run_id == link.delegation_id
        assert child.status == "completed", child.error
        record = engine.agents.relations.get_delegation(link.delegation_id)
        assert record.status == "completed" and record.result["delivered"]
        assert "text" not in record.result
        [message] = [
            m for m in engine.sessions.query.list_messages(sid).messages if m.role == "tool_result"
        ]
        outcome = message.content[0]["result"]
        assert json.loads(outcome["content"])["result"] == "  Evidence found\nwith details.  "
        assert (
            outcome["structured"]["result"]["result_message_id"]
            == record.result["result_message_id"]
        )
        assert outcome["structured"]["result"]["usage"] == record.result["usage"]
        assert engine.sessions.query.get_run(sid, parent.run_id).status == "completed"
        assert [m.content for m in engine.sessions.query.list_messages(sid).messages][
            -1
        ] == "Parent final"
        await engine.recovery.recover()
        assert len(provider.requests) == 3
        assert len(engine.agents.tree(sid)) == 2


@pytest.mark.asyncio
async def test_due_occurrence_recovers_exact_claim_and_reuses_session(tmp_path):
    clock = now().replace(minute=0, second=0, microsecond=0)
    provider = Script(reply("first"), reply("second"))
    providers = {"default": lambda _: provider}
    async with build_engine(tmp_path, providers=providers) as engine:
        task = engine.tasks.create(
            "Inspect",
            TaskSchedule("hourly", clock),
            AgentTaskTarget("Inspect files", str(tmp_path), "default", session_mode="reuse"),
            at=clock,
        )
        assert engine.tasks.dispatch_due(clock) == 1
        original = engine.tasks.store.list_executions(task.task_id)[0]
        assert engine.tasks.dispatch_due(clock) == 0
    async with build_engine(tmp_path, providers=providers) as engine:
        run = await asyncio.wait_for(engine.serve_one(), 3)
        assert run.run_id == original.run_id and run.status == "completed"
        assert engine.sessions.get(run.session_id).meta.interaction_mode == "unattended"
        latest = engine.tasks.store.get_task(task.task_id)
        assert latest.status == "waiting" and latest.active_execution_id is None
        assert engine.tasks.dispatch_due(latest.next_run_at) == 1
        assert (await engine.serve_one()).session_id == run.session_id
        assert [e.status for e in engine.tasks.store.list_executions(task.task_id)] == [
            "completed",
            "completed",
        ]


@pytest.mark.asyncio
async def test_service_drains_after_snapshot_and_duplicate_catalog_rolls_back(tmp_path):
    path = tmp_path / "package"
    path.mkdir()
    (path / "plugin.py").write_text(
        "from ouro.sdk.plugins import *\n"
        "def register(ctx):\n"
        " class Service:\n"
        "  async def start(self): (ctx.data_dir/'started').touch()\n"
        "  async def close(self): (ctx.data_dir/'closed').touch()\n"
        " return PluginRegistration(extensions=EngineExtensions(services=(Service(),)))\n",
        encoding="utf-8",
    )
    async with build_engine(tmp_path) as engine:
        host = engine.plugins.host
        host.install(path, "service")
        await host.configure("service", enabled=True)
        data = tmp_path / "extensions" / "data" / "service"
        assert (data / "started").exists()
        with closing(host.snapshot()):
            await host.configure("service", enabled=False)
            await asyncio.sleep(0)
            assert not (data / "closed").exists()
        await asyncio.sleep(0)
        assert (data / "closed").exists()
        await install(engine, "inprocess-command")
        host.install(EXAMPLES / "inprocess-command", "duplicate")
        with pytest.raises(ValueError, match="duplicate"):
            await host.configure("duplicate", enabled=True)
        assert not next(p["enabled"] for p in host.installed() if p["name"] == "duplicate")


@pytest.mark.asyncio
async def test_mcp_stdio_capability(tmp_path):
    source = tmp_path / "mcp-package"
    source.mkdir()
    server = Path(__file__).resolve().parents[1] / "mcp" / "fixtures" / "echo_server.py"
    config = {"command": sys.executable, "args": [str(server), "--transport", "stdio"]}
    (source / "plugin.py").write_text(
        "from ouro.sdk.plugins import Capabilities, MCP, PluginRegistration\n"
        "def register(ctx):\n"
        f"    return PluginRegistration(Capabilities(mcp=(MCP('echo',{config!r}),)))\n",
        encoding="utf-8",
    )
    provider = Script()
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        engine.plugins.host.install(source, "remote")
        await engine.plugins.host.configure("remote", enabled=True)
        with closing(engine.plugins.host.snapshot()) as snapshot:
            matches = [name for name in snapshot.tools if "echo" in name.lower()]
            assert matches and all(snapshot.tool_runtime(name) for name in matches)

            [name] = matches
            provider.rounds.extend(
                [[call(name, {"value": "engine request"}), StreamChunk("done")], reply("Received.")]
            )
            sid = (
                await engine.sessions.create_with_input(
                    SessionMeta(approval_mode="auto"),
                    SessionUiMeta(),
                    QueuedInput({"text": "Echo a value."}),
                )
            ).meta.session_id
            run = await engine.serve_one()
            assert run.status == "completed", run.error
            result = next(
                m
                for m in engine.sessions.query.list_messages(sid).messages
                if m.role == "tool_result"
            )
            assert "engine request" in str(result.content) and not result.content[0]["is_error"]
            await engine.plugins.host.configure("remote", enabled=False)
            remote = snapshot.tool_runtime(name)
            assert (
                remote.permission(
                    engine.sessions.get(sid),
                    ToolCallRecord("batch", "call", 0, name, {}),
                    snapshot.tools[name],
                )
                == "deny"
            )
