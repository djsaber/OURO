"""The optional runtime exercised through the normal model loop and real storage."""

import asyncio
import json
import os
import subprocess
import sys
from contextlib import aclosing
from pathlib import Path

import pytest

from ouro.adapters.monty import MontyRuntime
from ouro.bootstrap import build_configuration, build_engine
from ouro.kernel.ports.provider import StreamChunk
from ouro.kernel.ports.tools import ProgramCompleted, ToolRequest
from ouro.kernel.program import LIMITS, ProgramError
from ouro.kernel.session import QueuedInput, SessionMeta, SessionUiMeta
from tests.app.support import Script, program_directory, reply
from tests.app.test_engine import call
from tests.app.test_engine_extensions import session

pytest.importorskip("pydantic_monty")


def request(code):
    return [call("RunCode", {"code": code}), StreamChunk("done")]


def enable(path, **overrides):
    build_configuration(path).execution.update_tool_execution(ptc_enabled=True, ptc_tools=overrides)


def receipts(engine, sid):
    return [
        b
        for m in engine.sessions.query.list_messages(sid).messages
        if m.role == "tool_result"
        for b in m.content
    ]


async def test_builtin_ptc_routes_keep_user_facing_results_native(tmp_path):
    enable(tmp_path)
    script = Script(reply())
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        await session(engine, "Inspect.")
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        [request] = script.requests
        native = {tool.name for tool in request.tools}
        directory = request.system_prompt.split("<programmatic_tools>")[1].split(
            "</programmatic_tools>"
        )[0]
        program = {
            json.loads(line)["name"]
            for line in directory.splitlines()
            if line.startswith('{"name"')
        }
        assert native == {
            "AskUser",
            "ViewImage",
            "TodoList",
            "SpawnAgent",
            "RunCode",
            "EnterPlanMode",
            "ExitPlanMode",
            "CreateGoal",
            "UpdateGoal",
        }
        assert {
            "Read",
            "Write",
            "Edit",
            "Glob",
            "Grep",
            "GetGoal",
            "SendAgentMessage",
            "InterruptAgent",
        } <= program
        assert native.isdisjoint(program)


async def test_spec_example_runs_through_actual_glob_read_and_monty(tmp_path):
    enable(tmp_path)
    specs = tmp_path / "docs/specs"
    specs.mkdir(parents=True)
    (specs / "check.md").write_text("PRIVATE inspection approval")
    spec = Path(__file__).parents[2] / "docs/specs/tools-and-interactions.md"
    doc = spec.read_text(encoding="utf-8")
    body = doc.split("```python\n", 1)[1].split("```", 1)[0]
    script = Script(request(body), reply())
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = await session(engine, "inspect", workspace=str(tmp_path), approval_mode="auto")
        end = await engine.runs.serve_one()
        assert end.status == "completed", end.error
        [parent] = receipts(engine, sid)
        assert not parent["is_error"], parent
        assert json.loads(parent["result"]["content"]) == {
            "checked": 1,
            "hits": ["check.md"],
            "incomplete": [],
            "failed": [],
        }
        assert end.checkpoint["tool_count"] == 2
        assert len(script.requests) == 2
        for msg in script.requests:
            names = [t.name for t in msg.tools]
            [entry] = [t for t in msg.tools if t.name == "RunCode"]
            assert entry.identity == "ouro.host/tools/RunCode"
            assert "Glob" not in names and "ExitPlanMode" in names
            assert msg.system_prompt.count("<programmatic_tools>") == 1
            assert "PRIVATE inspection" not in str(msg)


@pytest.mark.parametrize(
    "code",
    [
        "import os\nreturn {'value':os.getenv('HOME')}",
        "import socket\nsocket.socket()",
        "import subprocess\nsubprocess.run([])",
        "import datetime\ndatetime.datetime.now()",
        "import random\nrandom.random()",
        "import time\ntime.sleep(1)",
        "open('anything')",
        "return {'value': unknown_host_name}",
        "call('Read', a={})",
        "call('Read')",
        "while True: pass",
        "return {'value':[0]*10000000}",
    ],
)
async def test_real_runtime_denies_unsupported_access_or_overrun(code):
    async with aclosing(MontyRuntime()) as runtime:
        with pytest.raises(ProgramError):
            await runtime.start(code, LIMITS)


async def test_real_cancel_during_resume_reaps_worker_before_return(monkeypatch):
    from ouro.adapters import monty

    workers = []
    managed = monty.managed_session

    async def collect(worker):
        workers.append(worker)

    monkeypatch.setattr(
        monty, "managed_session", lambda *a, **kw: managed(*a, on_open=collect, **kw)
    )

    async def run():
        async with aclosing(MontyRuntime()) as runtime:
            step = await runtime.start("call('Test',{})\nwhile True: pass", LIMITS)
            assert step == ToolRequest("Test", {})
            await runtime.resume({})

    task = asyncio.create_task(run())
    async with asyncio.timeout(4):
        while not workers or workers[0].cpu_times().user == 0:
            if task.done():
                await task
            await asyncio.sleep(0.002)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not workers[0].is_running()


async def test_real_runtime_replay_data_and_line_numbers():
    async with aclosing(MontyRuntime()) as runtime:
        event = await runtime.start(
            """
            import json
            import re
            a=call("lookup-1", {"-C":sorted(json.loads('[2,1]'))})
            if a["is_error"]:
                return {"value":re.findall("[a-z]+",a["content"])}
            return {"value":0}
        """,
            LIMITS,
        )
        assert event == ToolRequest("lookup-1", {"-C": [1, 2]})
        assert await runtime.resume({"is_error": True, "content": "abc123"}) == ProgramCompleted(
            {"value": ["abc"]}
        )
    async with aclosing(MontyRuntime()) as runtime:
        with pytest.raises(ProgramError, match="line 2"):
            await runtime.start("x=0\nreturn {'value':1/x}", LIMITS)


async def test_real_suspension_cap_is_a_host_limit():
    async with aclosing(MontyRuntime()) as runtime:
        event = await runtime.start("for i in range(33): call('Read', {})", LIMITS)
        for _ in range(31):
            assert event == ToolRequest("Read", {})
            event = await runtime.resume({})
        with pytest.raises(ProgramError, match="32 steps") as error:
            await runtime.resume({})
        assert error.value.code == "step_limit"


async def launch(path):
    code = """
reads = []
for name in ["input.txt", "missing.txt", "last.txt"]:
    reads.append(call("Read", {"path":name}))
w = call("Write", {"path":"a.txt","content":reads[0]["content"],"mode":"append"})
answer = call("AskUser", {"questions":[{"id":"c","header":"Choice","question":"Choose",
    "options":[{"label":"A","description":"a"},{"label":"B","description":"b"}]}]})
errors = [r["is_error"] for r in reads]
return {"value":[errors, w["structured"]["bytes"], answer["structured"]["answer"]]}
"""
    script = Script(request(code))
    async with build_engine(path, providers={"default": lambda _: script}) as engine:
        sid = await session(engine, "start", workspace=str(path))
        run = await engine.runs.serve_one()
        assert run.status == "suspended", run.error
        [waiting] = engine.sessions.query.get_active_tool_batch(sid, run.run_id).calls
        assert waiting.tool_name == "Write", waiting
        (path / "ids").write_text(json.dumps([sid, run.run_id]))


async def approve(path):
    async with build_engine(path, providers={"default": lambda _: Script()}) as engine:
        ids = json.loads((path / "ids").read_text())
        [waiting] = engine.sessions.query.get_active_tool_batch(*ids).calls
        event = {"approved": True, "arguments": waiting.arguments | {"path": "b.txt"}}
        run = await engine.runs.resume(
            *ids, expected_call=waiting, answers={waiting.tool_call_id: event}
        )
        assert run.status == "suspended", run.error
        [question] = engine.sessions.query.get_active_tool_batch(*ids).calls
        assert question.tool_name == "AskUser", question


async def test_fresh_hosts_resume_edited_write_then_question_after_disabling(tmp_path):
    enable(tmp_path, **{"ouro.host/tools/AskUser": True})
    build_configuration(tmp_path).execution.set_tool_permission("Write", "approval")
    (tmp_path / "input.txt").write_text("PRIVATE DATA")
    (tmp_path / "last.txt").write_text("LAST")
    for seed, entry in enumerate(("launch", "approve")):
        command = (
            f"from tests.app.test_ptc_runtime import {entry}, asyncio, Path, sys; "
            f"asyncio.run({entry}(Path(sys.argv[1])))"
        )
        await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", command, str(tmp_path)],
            check=True,
            env=os.environ | {"PYTHONHASHSEED": str(seed)},
            timeout=25,
        )
        (tmp_path / "input.txt").write_text("changed!")
        (tmp_path / "missing.txt").write_text("now present")
        (tmp_path / "last.txt").unlink(missing_ok=True)
    assert not (tmp_path / "a.txt").exists()
    file = tmp_path / "b.txt"
    assert file.read_text().count("PRIVATE DATA") == 1
    build_configuration(tmp_path).execution.update_tool_execution(ptc_enabled=False)
    script = Script(reply())
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        ids = json.loads((tmp_path / "ids").read_text())
        [question] = engine.sessions.query.get_active_tool_batch(*ids).calls
        value = {"answers": {"c": ["B"]}}
        done = await engine.runs.resume(
            *ids,
            expected_call=question,
            answers={question.tool_call_id: {"kind": "answer", "value": value}},
        )
        assert done.status == "completed", done.error
        assert done.checkpoint["tool_count"] == 5
        [parent] = receipts(engine, ids[0])
        assert json.loads(parent["result"]["content"]) == [
            [False, True, False],
            len(file.read_bytes()),
            value,
        ]
        assert file.read_text().count("PRIVATE DATA") == 1
        assert not any(t.name == "RunCode" for t in script.requests[0].tools)
        assert "PRIVATE DATA" not in str(script.requests)


@pytest.mark.parametrize(
    "ptc,violate,large",
    [(False, False, False), (True, False, False), (True, True, False), (True, False, True)],
)
async def test_exit_plan_mode_native_and_real_monty(tmp_path, ptc, violate, large):
    args = {"options": [{"label": "A"}, {"label": "B"}]}
    if ptc:
        enable(tmp_path, **{"plan:ExitPlanMode": True})
        code = f'row=call("ExitPlanMode",{json.dumps(args)})\n'
        if violate:
            code += 'call("Write", {"path":"forbidden","content":"bad"})\n'
        first = request(code + 'return {"value":row["structured"]["selected_option"]}')
    else:
        first = [call("ExitPlanMode", args), StreamChunk("done")]
    script = Script(first, reply())
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = engine.sessions.create(
            SessionMeta(workspace=str(tmp_path), approval_mode="auto"), SessionUiMeta()
        ).meta.session_id
        path = Path((await engine.plugins.command(sid, "plan", "on"))["data"]["plan_path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        plan = "PRIVATE PLAN" * (14000 if large else 1)
        path.write_text(plan)
        await engine.sessions.enqueue(sid, QueuedInput({"text": "review"}))
        run = await engine.runs.serve_one()
        assert run.status == "suspended", run.error
        [waiting] = engine.sessions.query.get_active_tool_batch(sid, run.run_id).latest
        assert waiting.arguments == args and waiting.interaction["request"]["plan"] == plan
        event = {"kind": "answer", "value": {"action": "accept", "option": "B"}}
        done = await engine.runs.resume(
            sid, run.run_id, expected_call=waiting, answers={waiting.tool_call_id: event}
        )
        assert done.status == "completed", done.error
        assert not engine.sessions.get(sid).modes.modes
        assert done.checkpoint["tool_count"] == 1
        [result] = receipts(engine, sid)
        assert result["is_error"] == (violate or large)
        assert "decision_summary" not in result["result"]
        text = result["result"]["content"]
        if ptc and not (violate or large):
            assert json.loads(text) == "B"
        else:
            assert "Selected option: B" in text
        if large:
            assert "256 KiB" in text
        if violate or large:
            assert "committed" in text and "PRIVATE PLAN" not in text
            assert len(text) <= 1024 and str(path) not in text
            assert not (tmp_path / "forbidden").exists()


@pytest.mark.parametrize("transport_error", [False, True])
async def test_mcp_error_result_can_be_aggregated_but_transport_failure_stops(
    home, transport_error
):
    from ouro.app.execution.programmatic import Programs
    from ouro.mcp.models import MCPRemoteTool, MCPRemoteToolResult, MCPServerConfig
    from ouro.mcp.tool_adapter import adapt_mcp_tool, mcp_tool_result
    from ouro.tools import ToolRegistry
    from ouro.tools.engine import EngineTools

    seen = []

    async def invoke(server_id, name, invocation, context):
        assert (server_id, name) == ("remote", "lookup-1")
        i = invocation.arguments["-C"]
        seen.append(i)
        if i == 1 and transport_error:
            raise ConnectionError("transport lost")
        return mcp_tool_result(invocation, MCPRemoteToolResult(content="PRIVATE", is_error=i == 1))

    server = MCPServerConfig(
        server_id="remote", name="Remote", transport="sse", url="https://example.com"
    )
    remote = MCPRemoteTool(
        name="lookup-1", input_schema={"type": "object", "properties": {"-C": {"type": "integer"}}}
    )
    registry = ToolRegistry()
    registry.register(adapt_mcp_tool(server, remote, invoke))
    runtime = EngineTools(registry, lambda s, d: "auto")
    code = """
rows = []
for i in range(3):
    row = call("remote__lookup-1", {"-C": i})
    rows.append(row["is_error"])
return {"value": rows}
"""
    with home(Script(request(code), reply()), runtime) as h:
        h.host.tools = runtime.definitions()
        h.pipeline.programs = Programs(MontyRuntime, program_directory)
        sid = h.create()
        await h.sessions.enqueue(sid, QueuedInput({"text": "go"}))
        done = await h.engine.serve_one()
        assert done.status == "completed", done.error
        [result] = [
            b
            for m in h.store.query.list_messages(sid).messages
            if m.role == "tool_result"
            for b in m.content
        ]
        assert result["is_error"] == transport_error
        assert seen == ([0, 1] if transport_error else [0, 1, 2])
        if not transport_error:
            assert json.loads(result["result"]["content"]) == [False, True, False]
        assert "PRIVATE" not in str(h.host.provider.requests)


@pytest.mark.parametrize("indent", ["", "    "])
async def test_monty_preserves_multiline_arguments_and_local_python(indent):
    literal = "first\nsecond\n  third\n"
    code = f'''
{indent}from json import loads
{indent}import math
{indent}def twice(n):
{indent}    return n * 2
{indent}first = next(iter(loads("[3, 4]")))
{indent}f = lambda x: twice(x) + math.sqrt(4)
{indent}text = """{literal}"""
{indent}call("Write", {{"content": text, "count": f(first)}})
{indent}return {{"value": text}}
'''
    async with aclosing(MontyRuntime()) as runtime:
        event = await runtime.start(code, LIMITS)
        assert event == ToolRequest("Write", {"content": literal, "count": 8})
        assert await runtime.resume({}) == ProgramCompleted({"value": literal})


@pytest.mark.parametrize("code", ["{'value': 1}", "return {'value': {1, 2}}"])
async def test_non_json_or_missing_return_is_rejected_by_host(tmp_path, code):
    enable(tmp_path)
    script = Script(request(code), reply())
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = await session(engine, "compute")
        assert (await engine.runs.serve_one()).status == "completed"
        [parent] = receipts(engine, sid)
        assert parent["is_error"]


async def test_failed_worker_start_is_not_model_feedback(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    from ouro.adapters import monty
    from ouro.kernel.errors import ConfigError

    @asynccontextmanager
    async def broken(*args, **kwargs):
        raise ConfigError("Cannot verify worker ownership")
        yield

    enable(tmp_path)
    script = Script(request("return {'value':1}"), reply())
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        monkeypatch.setattr(monty, "managed_session", broken)
        sid = await session(engine, "compute")
        run = await engine.runs.serve_one()
        assert run.termination_reason == "failed"
        assert "Cannot verify worker ownership" in run.error
        assert len(script.requests) == 1 and not receipts(engine, sid)
        assert run.checkpoint.get("error_code") != "tool_execution_failed"


def test_environment_is_rechecked_after_success(monkeypatch, tmp_path):
    import psutil

    from ouro.adapters import monty
    from ouro.kernel.errors import ConfigError

    monkeypatch.setattr(psutil, "version_info", (7, 2, 5))
    monty.require_runtime()
    with monkeypatch.context() as changes:
        changes.setattr(monty, "version", lambda p: "1.6.0")
        with pytest.raises(ConfigError, match="unqualified"):
            monty.require_runtime()
    monkeypatch.setattr(monty, "worker_path", lambda: tmp_path / "missing-worker")
    with pytest.raises(ConfigError, match="Monty 1.7.0"):
        monty.require_runtime()


@pytest.mark.parametrize(
    "tail", ["return None", "return {'value':1/0}", "return {'value':'z'*70000}"]
)
async def test_goal_decision_survives_invalid_return_runtime_error_and_size_limit(tmp_path, tail):
    enable(tmp_path, **{"goal:CreateGoal": True})
    code = 'call("CreateGoal", {"objective":"PRIVATE OBJECTIVE"})\n' + tail
    script = Script(request(code), reply())
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = await session(engine, "create", approval_mode="auto", workspace=str(tmp_path))
        done = await engine.runs.serve_one()
        assert done.status == "completed", done.error
        [parent] = receipts(engine, sid)
        assert parent["is_error"] and done.checkpoint["tool_count"] == 1
        content = parent["result"]["content"]
        assert "Goal created and active" in content and "committed" in content
        assert "PRIVATE OBJECTIVE" not in content and len(content) <= 1024
