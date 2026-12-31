"""The optional runtime exercised through the normal model loop and real storage."""

import asyncio
import json
import os
import subprocess
import sys
from contextlib import aclosing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ouro.adapters.monty import MontyRuntime
from ouro.bootstrap import build_configuration, build_engine
from ouro.kernel.ports.provider import ProviderStreamEvent
from ouro.kernel.ports.tools import ProgramCompleted, ToolRequest
from ouro.kernel.program import ProgramError
from ouro.kernel.session import QueuedInput, SessionMeta, SessionUiMeta
from ouro.prompts import UNATTENDED_QUESTION_PROMPT
from tests.app.support import Script, program_directory, reply
from tests.app.test_engine import call
from tests.app.test_engine_extensions import session

pytest.importorskip("pydantic_monty")

SUBMITTED = datetime(2026, 12, 1, tzinfo=UTC)


def request(code):
    return [call("RunCode", {"code": code}), ProviderStreamEvent("done")]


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
        directory = request.system_prompt.split("<programmatic-tools>")[1].split(
            "</programmatic-tools>"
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


async def test_rejected_native_read_can_be_corrected_with_run_code(tmp_path):
    enable(tmp_path)
    (tmp_path / "note.txt").write_text("sample text")
    script = Script(
        [call("Read", {"path": "note.txt"}), ProviderStreamEvent("done")],
        request('arguments = {"path": "note.txt"}\nreturn call("Read", arguments)["content"]'),
        reply(),
    )
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = await session(
            engine, "Read the note.", workspace=str(tmp_path), approval_mode="full_auto"
        )
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        rejected, corrected = receipts(engine, sid)
        assert rejected["is_error"] and rejected["started_at"] is None
        hint = rejected["result"]["content"]
        assert "RunCode" in hint and 'call("Read", arguments)' in hint
        assert "note.txt" not in hint
        assert corrected["name"] == "RunCode" and not corrected["is_error"]
        assert "sample text" in corrected["result"]["content"]
        assert run.checkpoint.tool_count == 1


async def test_glob_and_read_run_through_monty_runtime(tmp_path):
    enable(tmp_path)
    specs = tmp_path / "docs/specs"
    specs.mkdir(parents=True)
    (specs / "check.md").write_text("PRIVATE inspection approval")
    body = """listing = call("Glob", {"path": "docs/specs", "pattern": "*.md"})
if listing["is_error"]:
    return {"status": "listing_failed", "hits": []}

names = listing["structured"]["matches"][:5]
hits, failed, incomplete = [], [], []
for name in names:
    page = call("Read", {"path": "docs/specs/" + name, "limit": 30})
    if page["is_error"]:
        failed.append(name)
        continue
    if "approval" in page["content"].lower():
        hits.append(name)
    next_line = page["structured"]["next_offset"]
    if (
        page["output_truncated"]
        or page["structured"]["line_truncated"]
        or (next_line is not None and next_line <= 30)
    ):
        incomplete.append(name)

return {
    "checked": len(names) - len(failed),
    "hits": hits,
    "failed": failed,
    "incomplete": incomplete,
}"""
    script = Script(request(body), reply())
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = await session(engine, "inspect", workspace=str(tmp_path), approval_mode="full_auto")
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
        assert end.checkpoint.tool_count == 2
        assert len(script.requests) == 2
        for msg in script.requests:
            names = [t.name for t in msg.tools]
            [entry] = [t for t in msg.tools if t.name == "RunCode"]
            assert entry.identity == "ouro.host/tools/RunCode"
            assert "Glob" not in names and "ExitPlanMode" in names
            assert msg.system_prompt.count("<programmatic-tools>") == 1
            assert "PRIVATE inspection" not in str(msg)


@pytest.mark.parametrize(
    "code,error_code,details",
    [
        ("import os\nos.getenv('private')", "sandbox_denied", ("os.getenv", "line 2", "call(")),
        ("import socket\nsocket.socket()", "runtime_error", ("socket", "line 1")),
        ("import subprocess\nsubprocess.run([])", "runtime_error", ("subprocess", "line 1")),
        (
            "    x = '这是一段较长的中文字符串'\n    open('private')\n    x",
            "sandbox_denied",
            ("open", "line 2", "Read", "Write"),
        ),
        ("import os\nos.listdir('private')", "sandbox_denied", ("os.listdir", "line 2", "Glob")),
        ("__import__('re')", "sandbox_denied", ("__import__", "line 1", "import re")),
        ("return {'value': unknown_host_name}", "runtime_error", ("unknown_host_name", "line 1")),
        ("call()", "invalid_request", ("line 1", "call(name")),
        ("pass\ncall('Read', {}, {})", "invalid_request", ("line 2", "call(name")),
        ("other_host_function()", "sandbox_denied", ("other_host_function", "line 1", "call(")),
        ("{}['private']", "runtime_error", ("KeyError", "line 1", "dict.get")),
        ("def f(:\n    pass", "runtime_error", ("SyntaxError", "line 1", "column 7", "parameter")),
        ("raise SyntaxError('private')", "runtime_error", ("SyntaxError", "line 1")),
        ("raise ImportError('private')", "runtime_error", ("ImportError", "line 1")),
    ],
)
async def test_real_runtime_explains_failures_without_echoing_arguments(code, error_code, details):
    async with aclosing(MontyRuntime()) as runtime:
        with pytest.raises(ProgramError) as error:
            await runtime.start(code, SUBMITTED)
        assert error.value.code == error_code
        assert "private" not in str(error.value)
        for detail in details:
            assert detail in str(error.value)


@pytest.mark.parametrize(
    "field", ["content", "is_error", "structured", "output_truncated", "resources"]
)
async def test_call_attribute_error_suggests_the_matching_dict_key(field):
    async with aclosing(MontyRuntime()) as runtime:
        code = f'r = call("Read", {{"path": "private"}})\nprint(r.{field})'
        await runtime.start(code, SUBMITTED)
        with pytest.raises(ProgramError) as error:
            await runtime.resume({"content": "private"})
        assert error.value.code == "runtime_error"
        assert "AttributeError" in str(error.value)
        assert f'r["{field}"]' in str(error.value)
        assert "private" not in str(error.value)


@pytest.mark.parametrize(
    "tail", ["r.unknown", 'r["content"].content', 'raise AttributeError(r["content"])']
)
async def test_unrelated_attribute_error_does_not_expose_tool_output_or_suggest_keys(tail):
    async with aclosing(MontyRuntime()) as runtime:
        await runtime.start(f'r = call("Read")\n{tail}', SUBMITTED)
        with pytest.raises(ProgramError) as error:
            await runtime.resume({"content": "private"})
        assert "AttributeError" in str(error.value)
        assert "private" not in str(error.value) and "call()" not in str(error.value)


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
            step = await runtime.start("call('Test',{})\nwhile True: pass", SUBMITTED)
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


async def test_run_deadline_pauses_computation_even_without_a_tool_request(tmp_path):
    enable(tmp_path)
    build_configuration(tmp_path).execution.update_run_budget(max_elapsed_seconds=1)
    script = Script(request("while True: pass"))
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = await session(engine, "compute")
        async with asyncio.timeout(5):
            run = await engine.runs.serve_one()
        assert run.termination_reason == "paused" and run.error == "elapsed_time"
        assert run.checkpoint.program["settled_step"] == 0
        assert not receipts(engine, sid)


async def test_replay_skips_only_waits_before_recorded_requests(monkeypatch):
    waits = []

    async def sleep(delay):
        waits.append(delay)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    code = """
import time, asyncio
time.sleep(2)
call("GetGoal")
await asyncio.sleep(3)
call(name="Read", arguments={"path": "next"})
"""
    async with aclosing(MontyRuntime()) as runtime:
        assert await runtime.start(code, SUBMITTED, replay_steps=1) == ToolRequest("GetGoal", {})
        assert await runtime.resume({}) == ToolRequest("Read", {"path": "next"})
    assert waits == [3]


async def test_positional_tool_name_does_not_shadow_a_name_argument():
    async with aclosing(MontyRuntime()) as runtime:
        event = await runtime.start('call("lookup", name="Alice")', SUBMITTED)
        assert event == ToolRequest("lookup", {"name": "Alice"})


async def test_optional_import_can_fall_back_inside_the_program():
    code = """
try:
    import missing_library
except ImportError:
    return "fallback"
"""
    async with aclosing(MontyRuntime()) as runtime:
        assert await runtime.start(code, SUBMITTED) == ProgramCompleted("fallback")


async def test_print_fallback_respects_configured_tool_output_limit(tmp_path):
    enable(tmp_path)
    build_configuration(tmp_path).execution.update_tool_execution(max_output_chars=1024)
    script = Script(request("print('x' * 1024, end='')\nprint('tail')"), reply())
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = await session(engine, "print")
        assert (await engine.runs.serve_one()).status == "completed"
        [parent] = receipts(engine, sid)
        text = json.loads(parent["result"]["content"])
        assert len(text) == 1024 and text.endswith("[tool output truncated]")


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
            SUBMITTED,
        )
        assert event == ToolRequest("lookup-1", {"-C": [1, 2]})
        assert await runtime.resume({"is_error": True, "content": "abc123"}) == ProgramCompleted(
            {"value": ["abc"]}
        )
    async with aclosing(MontyRuntime()) as runtime:
        with pytest.raises(ProgramError, match="line 2"):
            await runtime.start("x=0\nreturn {'value':1/x}", SUBMITTED)


async def test_batch_reads_return_a_full_page_without_reissuing_the_program(tmp_path):
    enable(tmp_path)
    (tmp_path / "page").write_text("x" * 80000)
    code = """
for i in range(33):
    row = call("Read", path="page")
row["content"]
"""
    script = Script(request(code), reply())
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = await session(engine, "read", workspace=str(tmp_path), approval_mode="full_auto")
        end = await engine.runs.serve_one()
        [parent] = receipts(engine, sid)
        assert end.checkpoint.tool_count == 33
        assert not parent["is_error"], parent
        assert json.loads(parent["result"]["content"]) == "1\t" + "x" * 80000


async def test_programmatic_ask_user_receives_afk_guidance_as_tool_content(tmp_path):
    enable(tmp_path, **{"ouro.host/tools/AskUser": True})
    code = """
return call("AskUser", {"questions":[{"id":"c","header":"Choice","question":"Choose",
    "options":[{"label":"A","description":"a"},{"label":"B","description":"b"}]}]})
"""
    script = Script(request(code), reply())
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = await session(engine, "Choose.", unattended=True)
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        [parent] = receipts(engine, sid)
        result = json.loads(parent["result"]["content"])
        assert result["is_error"] is False and result["content"] == UNATTENDED_QUESTION_PROMPT
        assert "answer" not in result["structured"]
        assert all(UNATTENDED_QUESTION_PROMPT not in req.system_prompt for req in script.requests)


async def launch(path):
    code = """
import random, datetime
stamp = datetime.datetime.now().isoformat().replace(":", "-") + str(random.random())
reads = []
for name in ["input.txt", "missing.txt", "last.txt"]:
    reads.append(call("Read", {"path":name}))
w = call("Write", {"path":stamp + ".txt","content":reads[0]["content"],"mode":"append"})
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
    build_configuration(tmp_path).execution.update_permissions(
        tool_policy=("ouro.host/tools/Write", "ask")
    )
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
        assert done.checkpoint.tool_count == 5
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
        first = [call("ExitPlanMode", args), ProviderStreamEvent("done")]
    script = Script(first, reply())
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = engine.sessions.create(
            SessionMeta(workspace=str(tmp_path), approval_mode="full_auto"), SessionUiMeta()
        ).meta.session_id
        path = Path((await engine.plugins.command(sid, "plan", "on"))["data"]["plan_path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        plan = "PRIVATE PLAN" * (14000 if large else 1)
        path.write_text(plan)
        await engine.sessions.enqueue(sid, QueuedInput({"text": "review"}))
        run = await engine.runs.serve_one()
        assert run.status == "suspended", run.error
        [waiting] = engine.sessions.query.get_active_tool_batch(sid, run.run_id).latest
        assert waiting.arguments == args and waiting.interaction["request"]["body"] == plan
        event = {"kind": "answer", "value": {"action": "accept", "option": "B"}}
        done = await engine.runs.resume(
            sid, run.run_id, expected_call=waiting, answers={waiting.tool_call_id: event}
        )
        assert done.status == "completed", done.error
        assert not engine.sessions.get(sid).modes.modes
        assert done.checkpoint.tool_count == 1
        [result] = receipts(engine, sid)
        assert result["is_error"] == violate
        assert "notice" not in result["result"]
        text = result["result"]["content"]
        if ptc and not violate:
            assert json.loads(text) == "B"
        else:
            assert "Selected option: B" in text
        if violate:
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
    runtime = EngineTools(registry, lambda s, d: "allow")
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
    literal = "first\nsecond\n  third\n    fourth\n"
    code = f'''
{indent}from json import loads
{indent}import math
{indent}def twice(n):
{indent}    return n * 2
{indent}first = next(iter(loads("[3, 4]")))
{indent}f = lambda x: twice(x) + math.sqrt(4)
{indent}text = """{literal}"""
{indent}call("Write", {{"content": text, "count": f(first)}})
{indent}{{"value": text}}
'''
    async with aclosing(MontyRuntime()) as runtime:
        event = await runtime.start(code, SUBMITTED)
        assert event == ToolRequest("Write", {"content": literal, "count": 8})
        assert await runtime.resume({}) == ProgramCompleted({"value": literal})


@pytest.mark.parametrize(
    "code,expected",
    [
        ("return 42", 42),
        ("    x = 3\n    x + 1", 4),
        ("return 'x', 42", ["x", 42]),
        ("list(zip([1, 2], ['a', 'b']))", [[1, "a"], [2, "b"]]),
        (
            "import itertools\npairs = list(itertools.combinations([1,2,3], 2))\n"
            "return {'value': {'combinations': pairs}}",
            {"combinations": [[1, 2], [1, 3], [2, 3]]},
        ),
        ("[1, 2]", [1, 2]),
        ("return {'value': 1, 'unit': 'm'}", {"value": 1, "unit": "m"}),
        ("return None", None),
        ("print('hello')", "hello\n"),
        ("print('hidden')\nreturn 0", 0),
        ("{'value': 1}", 1),
    ],
)
async def test_program_returns_json_or_printed_output(tmp_path, code, expected):
    enable(tmp_path)
    script = Script(request(code), reply())
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = await session(engine, "compute")
        assert (await engine.runs.serve_one()).status == "completed"
        [parent] = receipts(engine, sid)
        assert not parent["is_error"], parent
        assert json.loads(parent["result"]["content"]) == expected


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
        assert run.checkpoint.error_code != "tool_execution_failed"


@pytest.mark.parametrize("tail", ["return {1, 2}", "return 1/0"])
async def test_goal_decision_survives_non_json_and_runtime_error(tmp_path, tail):
    enable(tmp_path, **{"goal:CreateGoal": True})
    code = 'call("CreateGoal", {"objective":"PRIVATE OBJECTIVE"})\n' + tail
    script = Script(request(code), reply())
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = await session(engine, "create", approval_mode="full_auto", workspace=str(tmp_path))
        done = await engine.runs.serve_one()
        assert done.status == "completed", done.error
        [parent] = receipts(engine, sid)
        assert parent["is_error"] and done.checkpoint.tool_count == 1
        content = parent["result"]["content"]
        assert "Goal created and active" in content and "committed" in content
        assert "PRIVATE OBJECTIVE" not in content and len(content) <= 1024


async def test_approval_after_a_program_mode_change_uses_committed_activations(tmp_path):
    plugin = tmp_path / "steps"
    plugin.mkdir()
    (plugin / "plugin.py").write_text(
        """
from ouro.sdk.plugins import *
async def start(c):
    return Result("ready",edits=(ModeEdit("stage",{}),))
async def finish(c):
    return Result("current" if c.session.activations["stage"] in c.request_activations else "stale")
def register(ctx):
    return PluginRegistration(Capabilities(tools=(
        Tool("StartStep","Start",start,effect="control"),
        Tool("FinishStep","Finish",finish,effect="control"),
    )),modes=(SessionMode("stage"),))
""",
        encoding="utf-8",
    )
    enable(tmp_path)
    build_configuration(tmp_path).execution.update_permissions(
        tool_policy=("steps:FinishStep", "ask")
    )
    script = Script(request('call("StartStep", {})\nreturn call("FinishStep", {})["content"]'))
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        await engine.plugins.install(plugin, "steps")
        await engine.plugins.configure("steps", enabled=True)
        sid = await session(engine, "run", workspace=str(tmp_path))
        run = await engine.runs.serve_one()
        assert run.suspend_reason == "approval", run
    async with build_engine(tmp_path, providers={"default": lambda _: Script(reply())}) as engine:
        (waiting,) = engine.sessions.query.get_active_tool_batch(sid, run.run_id).calls
        assert waiting.tool_name == "FinishStep"
        done = await engine.runs.resume(
            sid,
            run.run_id,
            expected_call=waiting,
            answers={waiting.tool_call_id: {"approved": True}},
        )
        assert done.status == "completed", done.error
        assert "current" in receipts(engine, sid)[0]["result"]["content"]


@pytest.mark.parametrize("ptc", [True, False])
@pytest.mark.parametrize("delivered", [True, False])
async def test_tool_mode_declares_whether_receipt_delivered_its_context(tmp_path, ptc, delivered):
    source = tmp_path / "steps"
    source.mkdir()
    (source / "plugin.py").write_text(
        f"""
from ouro.sdk.plugins import *
async def start(c):
    return Result("ready",edits=(ModeEdit("stage",dict(),context_delivered={delivered}),))
async def inject(session,payload):
    return dict(context="Instructions from stage")
def register(ctx):
    tool=Tool("StartStep","Start",start,effect="control")
    hook=Hook("before_model_request",inject,when_mode="stage")
    return PluginRegistration(
        Capabilities(tools=(tool,)), hooks=(hook,), modes=(SessionMode("stage"),)
    )
""",
        encoding="utf8",
    )
    if ptc:
        enable(tmp_path)
    first = (
        request('return call("StartStep", {})')
        if ptc
        else [call("StartStep", {}), ProviderStreamEvent("done")]
    )
    script = Script(first, reply())
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        await engine.plugins.install(source, "steps")
        await engine.plugins.configure("steps", enabled=True)
        sid = await session(engine, "run", workspace=str(tmp_path), approval_mode="full_auto")
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        messages = engine.sessions.query.list_messages(sid).messages
        assert sum(m.content == "Instructions from stage" for m in messages) == int(not delivered)
        assert engine.sessions.get(sid).modes.modes[0].context_delivered


@pytest.mark.parametrize("option", ["wrong", {}, {"label": " "}, {"label": "ok", "description": 7}])
async def test_invalid_review_options_fail_before_dispatch(tmp_path, option):
    first = [call("ExitPlanMode", {"options": [option]}), ProviderStreamEvent("done")]
    script = Script(first, reply())
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = engine.sessions.create(
            SessionMeta(workspace=str(tmp_path), approval_mode="full_auto"), SessionUiMeta()
        ).meta.session_id
        path = Path((await engine.plugins.command(sid, "plan", "on"))["data"]["plan_path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("Ready")
        await engine.sessions.enqueue(sid, QueuedInput({"text": "review"}))
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        [result] = receipts(engine, sid)
        assert result["is_error"] and "options" in str(result["result"])
        assert "unknown_outcome" not in str(result)
