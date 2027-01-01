from pathlib import Path

import pytest

from ouro.bootstrap import build_configuration, build_engine
from ouro.config.prompts import PromptDraft
from ouro.kernel.ports.provider import ProviderStreamEvent
from ouro.kernel.session import QueuedInput, SessionMeta, SessionUiMeta
from ouro.prompts import DEFAULT_SYSTEM_PROMPT, UNATTENDED_QUESTION_PROMPT

from .support import Script
from .test_engine import call, reply
from .test_engine_extensions import measured, session


@pytest.mark.parametrize("replacement", [None, "Review reports."])
async def test_switching_afk_preserves_the_system_prompt(tmp_path, replacement):
    provider = Script(reply("Ready."), reply("Working."), reply("Ready again."))
    config = build_configuration(tmp_path).prompts
    config.save_entry("addition", PromptDraft(text="Use the test data.", enabled=True))
    if replacement:
        config.save_entry("replacement", PromptDraft(text=replacement, enabled=True))
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        sid = await session(engine, "Start.", approval_mode="full_auto")
        assert (await engine.serve_one()).status == "completed"
        initial = provider.requests[0].system_prompt
        assert initial.startswith(replacement or DEFAULT_SYSTEM_PROMPT)
        assert "Use the test data." in initial and UNATTENDED_QUESTION_PROMPT not in initial

        for unattended in (True, False):
            engine.sessions.update_meta(sid, {"unattended": unattended})
            await engine.sessions.enqueue(sid, QueuedInput({"text": "Continue."}))
            assert (await engine.serve_one()).status == "completed"
            assert provider.requests[-1].system_prompt == initial
            assert provider.requests[-1].tools == provider.requests[0].tools


async def test_afk_replies_only_in_the_builtin_ask_user_result(tmp_path):
    question = {
        "id": "scope",
        "header": "Scope",
        "question": "Which scope?",
        "options": [{"label": name, "description": name} for name in ("Local", "Global")],
    }
    ask = measured(call("AskUser", {"questions": [question]}))
    provider = Script(ask, reply("Using local scope."), ask)
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        sid = await session(engine, "Pick a scope.", approval_mode="full_auto", unattended=True)
        with engine.events.observations() as events:
            run = await engine.serve_one()
        assert run.status == "completed", run.error
        observed = [events.get_nowait() for _ in range(events.qsize())]
        [event] = [e for e in observed if e.kind == "ask_user_requested"]
        assert event.payload["will_suspend"] is False

        before, after = provider.requests
        assert before.system_prompt == after.system_prompt
        assert UNATTENDED_QUESTION_PROMPT not in before.system_prompt
        assert all(
            UNATTENDED_QUESTION_PROMPT not in m.text for f in after.frames for m in f.messages
        )
        message = after.frames[-1].messages[-1]
        assert message.role == "tool_result"
        [receipt] = message.content
        assert receipt["name"] == "AskUser" and receipt["is_error"] is False
        assert receipt["result"]["content"] == UNATTENDED_QUESTION_PROMPT
        assert "answer" not in receipt["result"].get("structured", {})

        engine.sessions.update_meta(sid, {"unattended": False})
        await engine.sessions.enqueue(sid, QueuedInput({"text": "Pick again."}))
        pending = await engine.serve_one()
        assert pending.suspend_reason == "user_input"
        query = engine.sessions.query
        [question_call] = query.get_active_tool_batch(sid, pending.run_id).latest
        assert question_call.wait_id
        engine.sessions.update_meta(sid, {"unattended": True})
        [still_pending] = query.get_active_tool_batch(sid, pending.run_id).latest
        assert still_pending.status == "waiting_user"
        assert still_pending.wait_id == question_call.wait_id


async def test_afk_preserves_ask_user_validation_errors(tmp_path):
    provider = Script(measured(call("AskUser", {"questions": []})), reply("Done."))
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        await session(engine, "Pick a scope.", unattended=True)
        assert (await engine.serve_one()).status == "completed"
        [receipt] = provider.requests[-1].frames[-1].messages[-1].content
        assert receipt["is_error"] and receipt["status"] == "failed"
        assert "questions" in receipt["result"]["error"]


async def test_builtin_compaction_only_offers_tools_for_task_work(tmp_path):
    provider = Script(
        reply("Test failed."), reply("Investigating."), reply("<summary>Test failed.</summary>")
    )
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        sid = await session(engine, "Check the patch.")
        assert (await engine.serve_one()).status == "completed"
        await engine.sessions.enqueue(sid, QueuedInput({"text": "Find the cause."}))
        assert (await engine.serve_one()).status == "completed"
        run, record = await engine.runs.compact(sid)
        assert run.status == "completed", run.error
        assert record.summary == "Test failed."
        task, _, summary = provider.requests
        assert task.tools and not summary.tools


@pytest.mark.asyncio
async def test_plan_denies_outside_write_and_resolves_unattended_review(tmp_path):
    provider = Script()
    project = tmp_path / "project"
    project.mkdir()
    (project / "AGENTS.md").write_text("Use the offline fixture.", encoding="utf-8")
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        sid = await session(
            engine,
            "Prepare a plan.",
            workspace=str(project),
            approval_mode="full_auto",
            unattended=True,
        )
        path = Path((await engine.plugins.command(sid, "plan", "on"))["data"]["plan_path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        outside = project / "outside.txt"
        provider.rounds.extend(
            [
                [
                    call("Write", {"path": str(outside), "content": "blocked"}),
                    ProviderStreamEvent("done"),
                ],
                [
                    call("Write", {"path": str(path), "content": "Verify the schedule."}),
                    ProviderStreamEvent("done"),
                ],
                [call("ExitPlanMode"), ProviderStreamEvent("done")],
                reply("Ready."),
            ]
        )
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        assert not outside.exists() and path.read_text(encoding="utf-8") == "Verify the schedule."
        assert "Use the offline fixture." in provider.requests[0].system_prompt
        messages = engine.sessions.query.list_messages(sid).messages
        results = [m.content[0] for m in messages if m.role == "tool_result"]
        assert results[0]["is_error"] and "plan" in str(results[0]["result"]).lower()
        assert results[2]["result"]["structured"]["resolved_by"] == "host_policy"
        assert "unattended" in results[2]["result"]["content"]
        assert all(
            UNATTENDED_QUESTION_PROMPT not in item["result"].get("content", "") for item in results
        )
        assert not engine.sessions.get(sid).modes.modes


@pytest.mark.asyncio
async def test_model_goal_completion_releases_exclusivity_and_keeps_evidence(tmp_path):
    provider = Script(
        measured(call("UpdateGoal", {"status": "complete", "report": "The checks passed."})),
        reply("Delivered."),
    )
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        sid = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        await engine.plugins.command(sid, "goal", "Verify the checks")
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        goal = (await engine.plugins.command(sid, "goal", "status"))["data"]["goal"]
        assert (goal["status"], goal["report"], goal["tokens_used"]) == (
            "complete",
            "The checks passed.",
            5,
        )
        assert not engine.sessions.query.list_queued_inputs(sid)
        await engine.plugins.command(sid, "plan", "on")
        assert {m.mode_id for m in engine.sessions.get(sid).modes.modes} == {"goal", "plan"}


@pytest.mark.asyncio
async def test_dynamic_tool_invalidates_next_model_decision_and_passive_observer(tmp_path):
    pkg = tmp_path / "inventory"
    pkg.mkdir()
    (pkg / "plugin.py").write_text(
        "from ouro.sdk.plugins import *\n"
        "def register(ctx):\n"
        "    visible=True\n"
        "    async def withdraw(call):\n"
        "        nonlocal visible\n"
        "        visible=False\n"
        "        ctx.invalidate_tools()\n"
        "        return Result('Withdrawn.')\n"
        "    async def observe(session,event):\n"
        "        if event['kind']=='state': (ctx.data_dir/'observed').touch()\n"
        "    def tools():\n"
        "        return (\n"
        "            Tool('Withdraw','Remove this tool.',withdraw,effect='control'),\n"
        "        ) if visible else ()\n"
        "    return PluginRegistration(Capabilities(dynamic_tools=tools),\n"
        "        hooks=(Hook('on_event',observe),))\n",
        encoding="utf-8",
    )
    provider = Script([call("Withdraw"), ProviderStreamEvent("done")], reply("Done."))
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        await engine.plugins.host.install(pkg, "inventory")
        await engine.plugins.host.configure("inventory", enabled=True)
        sid = await session(engine, "Refresh the inventory.")
        assert (await engine.serve_one()).status == "completed"
        assert "Withdraw" in {t.name for t in provider.requests[0].tools}
        assert "Withdraw" not in {t.name for t in provider.requests[1].tools}
        assert (tmp_path / "extensions" / "data" / "inventory" / "observed").exists()
        assert engine.sessions.get(sid).state.active_run_id is None


@pytest.mark.asyncio
async def test_async_child_delivers_once_across_restarts(tmp_path):
    provider = Script(
        measured(
            call(
                "SpawnAgent",
                {"agent_id": "general", "execution_mode": "async", "task": "Find evidence."},
            )
        ),
        reply("Child dispatched."),
        reply("Evidence."),
        reply("Received."),
    )
    providers = {"default": lambda _: provider}
    async with build_engine(tmp_path, providers=providers) as engine:
        sid = await session(engine, "Dispatch.")
        parent = await engine.serve_one()
        assert parent.status == "completed", parent.error
        assert (await engine.serve_one()).status == "completed"
        [delivery] = engine.sessions.query.list_queued_inputs(sid)
        assert delivery.payload["text"] == "Evidence."
        assert delivery.mode == "steer"
        assert delivery.payload["semantic_attributes"]["agent_id"] == "general"
    async with build_engine(tmp_path, providers=providers) as engine:
        assert (await engine.serve_one()).status == "completed"
        await engine.recovery.recover()
        assert not engine.sessions.query.list_queued_inputs(sid)
        rows = engine.sessions.query.list_messages(sid).messages
        assert [m.content for m in rows if m.meta.semantic_tag == "subagent-result"] == [
            "Evidence."
        ]


@pytest.mark.asyncio
async def test_sync_child_followup_delivers_at_next_boundary_after_restart(tmp_path):
    provider = Script(
        measured(
            call(
                "SpawnAgent",
                {"agent_id": "general", "execution_mode": "sync", "task": "Find evidence."},
            )
        ),
        reply("First answer."),
        reply("Parent finished."),
        reply("  Follow-up evidence.\n"),
        reply("Received."),
    )
    providers = {"default": lambda _: provider}
    async with build_engine(tmp_path, providers=providers) as engine:
        sid = await session(engine, "Delegate.")
        parent = await engine.serve_one()
        assert parent.suspend_reason == "child_wait"
        await engine.serve_one()
        [link] = engine.agents.relations.list_delegations(sid)
        engine.agents.send(sid, link.delegation_id, "More detail.", steer=False, input_id="more")
        followup = await engine.runs.serve_one()
        assert followup.status == "completed"
    async with build_engine(tmp_path, providers=providers) as engine:
        [entry] = engine.sessions.query.list_queued_inputs(sid)
        assert entry.input_id == "delivery/more"
        assert entry.payload["text"] == "  Follow-up evidence.\n"
        assert entry.payload["semantic_attributes"]["delegation_id"] == link.delegation_id
        assert (await engine.serve_one()).status == "completed"
        await engine.recovery.recover()
        assert not engine.sessions.query.list_queued_inputs(sid)


async def test_tool_installed_skill_is_visible_to_the_next_model_decision(tmp_path):
    target = tmp_path / "skills" / "reviewer" / "SKILL.md"
    target.parent.mkdir(parents=True)
    text = "---\nname: reviewer\ndescription: Review a file.\n---\nRead the source carefully."
    provider = Script(
        [call("Write", {"path": str(target), "content": text}), ProviderStreamEvent("done")],
        reply("Installed reviewer."),
    )
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        sid = await session(
            engine,
            "Install the reviewer skill.",
            workspace=str(tmp_path),
            approval_mode="full_auto",
        )
        run = await engine.serve_one()
        assert run.status == "completed" and target.read_text(encoding="utf-8") == text
        initial, refreshed = provider.requests
        assert str(target) not in initial.system_prompt
        assert str(target) in refreshed.system_prompt
        assert "Review a file." in refreshed.system_prompt
        assert engine.sessions.query.list_messages(sid).messages[-1].text == "Installed reviewer."


async def test_plan_allows_registered_read_only_plugin_tools(tmp_path):
    package = tmp_path / "reader"
    package.mkdir()
    (package / "plugin.py").write_text(
        "from ouro.sdk.plugins import Capabilities, PluginRegistration, Result, Tool\n"
        "def register(ctx):\n"
        "    async def inspect(call):\n"
        "        return Result('Document inspected.')\n"
        "    return PluginRegistration(Capabilities(tools=(\n"
        "        Tool('InspectDocument', 'Inspect a document.', inspect, effect='read_only'),)))\n",
        encoding="utf-8",
    )
    script = Script([call("InspectDocument"), ProviderStreamEvent("done")], reply("Finished."))
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        await engine.plugins.install(package, "reader")
        await engine.plugins.configure("reader", enabled=True)
        sid = await session(engine, "Read the document.", workspace=str(tmp_path))
        await engine.plugins.command(sid, "plan", "on")
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        [message] = [
            m for m in engine.sessions.query.list_messages(sid).messages if m.role == "tool_result"
        ]
        assert message.content[0]["result"]["content"] == "Document inspected."
        assert message.content[0]["is_error"] is False
        assert any(mode.mode_id == "plan" for mode in engine.sessions.get(sid).modes.modes)


@pytest.mark.parametrize("active", ["plan", "goal"])
async def test_conflicting_mode_tool_is_a_business_rejection(tmp_path, active):
    tool = (
        call("CreateGoal", {"objective": "Other work"})
        if active == "plan"
        else call("EnterPlanMode")
    )
    provider = Script(measured(tool), reply("Continuing in the current mode."))
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        sid = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        await engine.plugins.command(sid, active, "on" if active == "plan" else "Existing work")
        if active == "plan":
            await engine.sessions.enqueue(sid, QueuedInput({"text": "Try another mode."}))
        [before] = engine.sessions.get(sid).modes.modes
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        [after] = engine.sessions.get(sid).modes.modes
        assert after.mode_id == active and before.activation_id == after.activation_id
        [receipt] = [
            m.content[0]
            for m in engine.sessions.query.list_messages(sid).messages
            if m.role == "tool_result"
        ]
        assert receipt["is_error"]
        assert "exclusive mode conflict" in str(receipt["result"])
        assert len(provider.requests) == 2


@pytest.mark.parametrize(
    "name", ["default", "faux", "openai-responses", "a/b", "Bad Name", "x" * 65]
)
async def test_reserved_or_malformed_provider_is_rejected_at_registration(tmp_path, name):
    package = tmp_path / "invalid"
    package.mkdir()
    (package / "plugin.py").write_text(
        "from ouro.sdk.plugins import *\ndef register(ctx):\n"
        "    return PluginRegistration(extensions=EngineExtensions(providers={"
        + repr(name)
        + ":lambda req:None}))\n",
        encoding="utf8",
    )
    async with build_engine(tmp_path) as engine:
        await engine.plugins.install(package, "single")
        with pytest.raises(ValueError, match="provider name"):
            await engine.plugins.configure("single", enabled=True)


async def test_parallel_conflicting_mode_edits_settle_without_failing_run(tmp_path):
    from ouro.config.runtime import RuntimeSettingsResolver

    RuntimeSettingsResolver(tmp_path).update_tool_execution(mode="parallel", max_concurrency=4)
    package = tmp_path / "parallel_modes"
    package.mkdir()
    (package / "plugin.py").write_text(
        """from ouro.sdk.plugins import *
def register(ctx):
    async def alpha(call):
        return Result('alpha', edits=(ModeEdit('alpha', {'v': 1}, exclusive=True),))
    async def beta(call):
        return Result('beta', edits=(ModeEdit('beta', {'v': 2}, exclusive=True),))
    return PluginRegistration(
        Capabilities(
            tools=(
                Tool('AlphaMode', 'Enter alpha.', alpha, effect='control', parallel=True),
                Tool('BetaMode', 'Enter beta.', beta, effect='control', parallel=True),
            )
        ),
        modes=(
            SessionMode('alpha', exclusive_domain='shared'),
            SessionMode('beta', exclusive_domain='shared'),
        ),
    )
""",
        encoding="utf8",
    )
    provider = Script(
        [call("AlphaMode", {}, 0), call("BetaMode", {}, 1), ProviderStreamEvent("done")],
        reply("Kept active mode."),
    )
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        await engine.plugins.install(package, "parallel_modes")
        await engine.plugins.configure("parallel_modes", enabled=True)
        sid = await session(engine, "Try both.", approval_mode="full_auto")
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        [active] = engine.sessions.get(sid).modes.modes
        assert active.mode_id == "alpha"
        harness_notes = [
            m.text for m in engine.sessions.query.list_messages(sid).messages if m.role == "harness"
        ]
        assert any("ToolModeChangeRejected" in note for note in harness_notes)
