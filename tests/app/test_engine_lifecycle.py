import asyncio
from contextlib import aclosing, closing
from dataclasses import replace
from datetime import timedelta

import pytest

from ouro.bootstrap import build_engine, plugin_store
from ouro.config.providers.manager import ProviderConfigManager
from ouro.kernel.context import ModelRequestHeader, RequestSettlement
from ouro.kernel.errors import ConflictError
from ouro.kernel.ports.provider import ProviderStreamEvent
from ouro.kernel.run import RunRecord
from ouro.kernel.schedule import TaskSchedule
from ouro.kernel.session import HistoryEdit, QueuedInput, SessionMeta, SessionUiMeta
from ouro.kernel.task import AgentTaskTarget
from ouro.kernel.values import now
from tests.app.support import ModelStub

from .support import Script
from .test_engine import EXAMPLES, call, reply
from .test_engine_extensions import session


async def test_overflow_resumes_conversation_with_complete_stream_and_unchanged_history(tmp_path):
    async with build_engine(tmp_path) as engine:
        sessions = engine.sessions
        sid = sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        sessions.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
        async with aclosing(engine.observe(sid, "conversation", reuse_history=True)) as events:
            assert "history" in (await anext(events))["payload"]
            with engine.events.session(sid) as channel:
                for _ in range(100):
                    channel.delta("text_delta", "abc")
                payload = (await anext(events))["payload"]
                assert payload["reuse_history"] and "history" not in payload
                assert payload["stream"]["text"] == "abc" * 100
                channel.delta("text_delta", "next")
                assert (await anext(events))["payload"] == {"text": "next"}


async def test_same_clock_refresh_reports_new_and_interrupted_request(tmp_path, monkeypatch):
    async with build_engine(tmp_path) as engine:
        sessions = engine.sessions
        sid = sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        run = sessions.ledger.start_run(sid, RunRecord(sid, 0), consumed_input_ids=(), messages=())
        frozen = sessions.get(sid).state.updated_at
        monkeypatch.setattr("ouro.adapters.sqlite.ledger.now", lambda: frozen)
        header = ModelRequestHeader("request", "default", {"metrics": {}, "previous_id": None})
        async with aclosing(engine.observe(sid, "conversation", reuse_history=True)) as events:
            assert (await anext(events))["payload"]["context_status"] is None
            with engine.events.session(sid) as channel:
                for step in (header, RequestSettlement("request", None, None, True)):
                    sessions.ledger.commit_turn_step(sid, run, messages=(), request_header=step)
                    channel.set_state({"request_id": "request" if step is header else None})
                    payload = (await anext(events))["payload"]
                    assert payload["reuse_history"]
                    status = payload["context_status"]
                    assert status["context_id"] == "request"
                    assert bool(status["interrupted_at"]) == (step is not header)


@pytest.mark.asyncio
async def test_configured_provider_endpoint_and_default_offline_route(tmp_path):
    async with build_engine(tmp_path) as engine:
        await session(engine, "Hello.")
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        await engine.plugins.install(EXAMPLES / "faux-provider", "example.faux")
        await engine.plugins.configure("example.faux", enabled=True)
    config = ProviderConfigManager(tmp_path)
    provider = config.create_provider(
        display_name="Extension", provider_type="custom", protocol="example.faux/providers/demo"
    )
    endpoint = config.create_endpoint(
        provider.provider_id,
        model_id="offline",
        context_window=24000,
        supports_image_input=True,
        make_default=True,
    )
    config.set_default_route(provider.provider_id, endpoint.endpoint_id)
    async with build_engine(tmp_path) as engine:
        with closing(engine.snapshot()) as snapshot:
            selected = snapshot.get_provider("default")({"max_output_tokens": 101})
            assert selected.context_budget.max_output_tokens == 101
            assert "image" in selected.input_modalities
        sid = await session(engine, "Check the configured endpoint.")
        run = await engine.serve_one()
        assert run.status == "completed", run.error
        assert engine.sessions.query.list_messages(sid).messages[-1].content == "Hello from OURO."
        header = engine.sessions.query.get_latest_request(sid).header
        assert (header.usage.model, header.usage.provider) == ("offline", provider.provider_id)
        assert header.context["metrics"]["budget"]["context_window"] == 24000


@pytest.mark.asyncio
async def test_clock_wakes_for_new_task_and_records_run_result(tmp_path):
    provider = Script(reply("Scheduled result."))
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        starts = now() + timedelta(milliseconds=100)
        task = engine.tasks.create(
            "Scheduled",
            TaskSchedule("custom", starts, unit="minutes"),
            AgentTaskTarget("Inspect the project.", str(tmp_path), "default"),
        )
        run = await asyncio.wait_for(engine.serve_one(), 5)
        [execution] = engine.tasks.store.list_executions(task.task_id)
        assert execution.run_id == run.run_id and execution.status == "completed"
        assert execution.result["text"] == "Scheduled result."
        assert engine.tasks.store.get_task(task.task_id).active_execution_id is None


@pytest.mark.asyncio
async def test_disabling_mode_owner_releases_exclusivity_and_held_command_batch(tmp_path):
    async with build_engine(tmp_path) as engine:
        sid = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        await engine.plugins.command(sid, "goal", "Finish the tests.")
        await engine.plugins.command(sid, "goal", "pause")
        await engine.plugins.configure("goal", enabled=False)
        assert not engine.sessions.get(sid).modes.modes
        await engine.plugins.command(sid, "plan", "on")
        assert [m.mode_id for m in engine.sessions.get(sid).modes.modes] == ["plan"]
        await engine.plugins.configure("goal", enabled=True)
        assert (await engine.plugins.command(sid, "goal", "status"))["data"]["goal"] is None
        assert not engine.sessions.query.list_queued_inputs(sid)


async def test_restart_releases_disabled_modes_across_pages_and_archives(tmp_path):
    async with build_engine(tmp_path) as engine:
        affected = []
        for index in range(101):
            ui = SessionUiMeta(archived=index % 2 == 0)
            sid = engine.sessions.create(SessionMeta(), ui).meta.session_id
            await engine.plugins.command(sid, "plan", "on")
            affected.append(sid)
        other = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        await engine.plugins.command(other, "goal", "Keep this goal")
        await engine.plugins.command(other, "goal", "pause")

    # Simulate shutdown after the settings commit but before mode cleanup.
    store = plugin_store(tmp_path)
    store.save(replace(store.get("plan"), enabled=False))
    async with build_engine(tmp_path) as engine:
        assert all(not engine.sessions.get(sid).modes.modes for sid in affected)
        assert [m.owner_id for m in engine.sessions.get(other).modes.modes] == ["goal"]


async def test_child_interrupt_accepts_concurrent_completion(tmp_path, monkeypatch):
    from ouro.kernel.errors import ConflictError

    from .test_engine import call
    from .test_engine_extensions import measured

    script = Script(
        measured(
            call("SpawnAgent", {"agent_id": "general", "execution_mode": "sync", "task": "Child"})
        ),
        reply("Child done"),
    )
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        parent = await session(engine, "Dispatch")
        await engine.serve_one()
        [link] = engine.agents.relations.list_delegations(parent)
        sid = link.child_session_id
        from ouro.app.sessions.inputs import input_message
        from ouro.kernel.run import RunRecord

        [item] = engine.sessions.query.list_queued_inputs(sid)
        run = engine.sessions.ledger.start_run(
            sid,
            RunRecord(sid, 0, run_id=item.input_id),
            consumed_input_ids=(item.input_id,),
            messages=(input_message(item),),
        )

        def finish_first(*args, **kwargs):
            engine.sessions.ledger.finish_run(sid, run.transition("completed"), messages=())
            raise ConflictError("Run already finished")

        monkeypatch.setattr(engine.sessions.ledger, "commit_turn_step", finish_first)
        engine.agents.interrupt(parent, link.delegation_id)
        assert engine.sessions.query.get_run(sid, run.run_id).status == "completed"


async def test_continue_reuses_failed_run_and_budget_after_reopening(tmp_path):
    class Interrupted(ModelStub):
        async def stream(self, request):
            yield ProviderStreamEvent("text_delta", text="Part")
            raise OSError("transport interrupted")

    async with build_engine(tmp_path, providers={"default": lambda _: Interrupted()}) as engine:
        sid = await session(engine, "Original input.")
        first = await engine.serve_one()
        assert first is not None and first.termination_reason == "failed"
        rounds = first.checkpoint.rounds
    provider = Script(reply("Finished."))
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        resumed = await engine.continue_session(sid)
        assert resumed.status == "completed", resumed.error
        assert resumed.run_id == first.run_id and resumed.budget == first.budget
        assert resumed.checkpoint.rounds == rounds + 1
        assert [(m.role, m.text) for m in engine.sessions.query.list_messages(sid).messages] == [
            ("user", "Original input."),
            ("assistant", "Part"),
            ("assistant", "Finished."),
        ]
        with pytest.raises(ConflictError, match="completed"):
            await engine.continue_session(sid)


async def test_continue_consumes_pending_input_and_respects_exact_history_cut(tmp_path):
    provider = Script(reply("First response."), reply("Recomputed response."))
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        empty = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        with pytest.raises(ConflictError, match="No retained input"):
            await engine.continue_session(empty)
        sid = await session(engine, "Retain this input.")
        first = await engine.continue_session(sid)
        [original, answer] = engine.sessions.query.list_messages(sid).messages
        engine.sessions.truncate(sid, answer.message_id, answer.message_id)
        second = await engine.continue_session(sid)
        assert second.status == "completed" and second.run_id != first.run_id
        assert second.history_epoch == first.history_epoch + 1
        [retained, replacement] = engine.sessions.query.list_messages(sid).messages
        assert retained == original and replacement.text == "Recomputed response."
        engine.sessions.truncate(sid, retained.message_id, replacement.message_id)
        with pytest.raises(ConflictError, match="No retained input"):
            await engine.continue_session(sid)


@pytest.mark.parametrize("explicit_continue", [False, True])
async def test_undo_defers_the_retained_queue_across_restart(tmp_path, explicit_continue):
    providers = {"default": lambda _: Script(reply("Done."))}
    async with build_engine(tmp_path, providers=providers) as engine:
        sid = await session(engine, "First.")
        await engine.serve_one()
        [prompt, response] = engine.sessions.query.list_messages(sid).messages
        waiting = QueuedInput({"text": "Retained."})
        await engine.sessions.enqueue(sid, waiting)
        engine.sessions.truncate(sid, response.message_id, response.message_id)
        assert await engine.serve_one() is None
        assert engine.sessions.query.input_receipt(sid, waiting.input_id).status == "pending"
    async with build_engine(tmp_path, providers=providers) as engine:
        assert not engine.runs.scheduler.pending
        assert engine.sessions.get(sid).state.queue_paused
        if explicit_continue:
            run = await engine.continue_session(sid)
            expected = "Retained."
        else:
            replacement = QueuedInput({"text": "Replacement."})
            await engine.sessions.enqueue(
                sid, replacement, edit=HistoryEdit(prompt.message_id, 1, 1)
            )
            assert engine.sessions.query.list_queued_inputs(sid)[0].input_id == replacement.input_id
            run = await engine.serve_one()
            expected = "Replacement."
        assert run.status == "completed", run.error
        history = engine.sessions.query.list_messages(sid).messages
        assert (
            next(m.text for m in history if m.run_id == run.run_id and m.role == "user") == expected
        )
        assert not engine.sessions.get(sid).state.queue_paused


async def test_scheduled_approval_survives_restart_with_one_execution(tmp_path):
    target = tmp_path / "restart.txt"
    script = Script(
        [
            call("Write", {"path": str(target), "content": "Approved after restart."}),
            ProviderStreamEvent("done"),
        ],
        reply("Written."),
    )
    providers = {"default": lambda _: script}
    due = now().replace(minute=0, second=0, microsecond=0)
    async with build_engine(tmp_path, providers=providers) as engine:
        task = engine.tasks.create(
            "Scheduled report",
            TaskSchedule("hourly", due),
            AgentTaskTarget(
                "Publish the report.",
                str(tmp_path),
                "default",
                approval_mode="ask",
                unattended=False,
            ),
            at=due,
        )
        assert engine.tasks.dispatch_due(due) == 1
        run = await engine.serve_one()
        assert run.suspend_reason == "approval"
        [claimed] = engine.tasks.store.list_executions(task.task_id)
        assert claimed.status == "paused" and claimed.awaiting_approval
        assert claimed.run_id == run.run_id
    async with build_engine(tmp_path, providers=providers) as engine:
        assert engine.tasks.dispatch_due(due) == 0
        assert not target.exists()
        sid, rid = claimed.session_id, claimed.run_id
        node = engine.sessions.get(sid)
        assert node.meta.namespace == "task" and node.ui.title == "Scheduled report"
        assert (node.meta.workspace, node.meta.approval_mode, node.meta.model_route) == (
            str(tmp_path),
            "ask",
            "default",
        )
        [waiting] = engine.sessions.query.get_active_tool_batch(sid, rid).calls
        assert waiting.status == "waiting_approval"
        completed = await engine.answer_call(
            sid,
            rid,
            waiting.batch_id,
            waiting.tool_call_id,
            waiting.attempt,
            {"approved": True},
            wait_id=waiting.wait_id,
        )
        assert completed.status == "completed" and completed.run_id == rid
        assert target.read_text(encoding="utf8") == "Approved after restart."
        [entry] = engine.tasks.store.list_executions(task.task_id)
        assert entry.execution_id == claimed.execution_id and entry.status == "completed"
        assert entry.result["text"] == "Written."


async def test_shared_root_budget_stops_the_second_queued_child_before_its_request(tmp_path):
    from contextlib import closing

    from .test_engine_extensions import measured

    script = Script(
        measured(ProviderStreamEvent("text_delta", text="Parent.")),
        measured(ProviderStreamEvent("text_delta", text="First result.")),
    )
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        engine.settings.update({"run_budget": {"max_input_tokens": 4}})
        sid = await session(engine, "Coordinate the children.")
        parent = await engine.serve_one()
        with closing(engine.snapshot()) as catalog:
            first, second = [
                engine.agents.spawn_host(
                    sid,
                    parent.run_id,
                    identity,
                    {"agent_id": "general", "task": identity, "execution_mode": "async"},
                    catalog.tools,
                )
                for identity in ("First", "Second")
            ]
        assert (await engine.serve_one()).status == "completed"
        paused = await engine.serve_one()
        assert paused.run_id == second.delegation_id
        assert paused.termination_reason == "paused" and "budget" in paused.error
        assert (
            engine.sessions.query.get_run(first.child_session_id, first.delegation_id).status
            == "completed"
        )
        measured_use = engine.agents.usage.tree_consumption(parent.run_id, tokens=True)
        assert measured_use.rounds == 2 and measured_use.input_tokens == 4
        assert measured_use.usage_known and len(script.requests) == 2


@pytest.mark.parametrize("interrupt", [False, True])
async def test_single_worker_advances_sync_child_question_without_unparking_parent(
    tmp_path, interrupt
):
    question = {
        "id": "scope",
        "header": "Scope",
        "question": "Which scope?",
        "options": [{"label": name, "description": name} for name in ("Local", "Global")],
    }
    script = Script(
        [
            call(
                "SpawnAgent",
                {"agent_id": "general", "execution_mode": "sync", "task": "Check scope."},
            ),
            call("Read", {"path": "missing"}, index=1),
            ProviderStreamEvent("done"),
        ],
        [call("AskUser", {"questions": [question]}), ProviderStreamEvent("done")],
        reply("Local scope."),
        reply("Parent done."),
    )
    async with build_engine(tmp_path, providers={"default": lambda _: script}) as engine:
        sid = await session(engine, "Delegate a question.", approval_mode="full_auto")
        engine.start_workers(1)
        async with asyncio.timeout(5):
            with engine.events.subscribe(sid, {}, include_deltas=False) as updates:
                while not (pending := engine.agents.interactions(sid)):
                    await updates.get()
        [interaction] = pending
        parent = engine.sessions.query.get_run(sid)
        assert parent.suspend_reason == "child_wait" and interaction.call.status == "waiting_user"
        assert interaction.call.wait_id
        assert parent.checkpoint.next_index == 0
        assert len(engine.sessions.query.get_active_tool_batch(sid, parent.run_id).calls) == 1
        if interrupt:
            engine.agents.interrupt(sid, interaction.delegation_id)
            child = engine.sessions.query.get_run(interaction.session_id, interaction.run_id)
            assert child.termination_reason == "aborted"
            assert child.checkpoint.tool_count == 1
            messages = engine.sessions.query.list_messages(interaction.session_id).messages
            assert messages[-1].role == "tool_result"
            assert messages[-1].content[0]["status"] == "aborted"
            assert messages[-1].content[0]["tool_call_id"] == interaction.call.tool_call_id
            return
        child = await engine.resolve_interaction(
            sid, interaction, {"kind": "answer", "value": {"answers": {"scope": ["Local"]}}}
        )
        assert child.status == "completed"
        assert engine.sessions.query.get_run(sid, parent.run_id).status == "completed"
        assert not engine.agents.interactions(sid)
        assert len(script.requests) == 4


async def test_command_can_hold_resume_and_stop_independently(tmp_path):
    source = tmp_path / "batch"
    source.mkdir()
    (source / "plugin.py").write_text(
        """
from ouro.sdk.plugins import *
async def batch(session,arg):
    if arg=="send": return Result("sent",inputs=(Input("work"),))
    if arg=="stop": return Result("stopped",run_action="stop")
    return Result("changed",input_action=arg)
def register(ctx):
    return PluginRegistration(Capabilities(commands=(Command("batch","Work",batch),)))
""",
        encoding="utf8",
    )
    async with build_engine(tmp_path) as engine:
        await engine.plugins.install(source, "batch")
        await engine.plugins.configure("batch", enabled=True)
        sid = engine.sessions.create(SessionMeta(), SessionUiMeta()).meta.session_id
        run = engine.sessions.ledger.start_run(
            sid, RunRecord(sid, 0), consumed_input_ids=(), messages=()
        )
        query = engine.sessions.query
        await engine.plugins.command(sid, "batch", "send")
        await engine.plugins.command(sid, "batch", "hold")
        assert not query.list_queued_inputs(sid)
        assert not query.get_run(sid, run.run_id).abort_requested
        await engine.plugins.command(sid, "batch", "resume")
        assert query.list_queued_inputs(sid)[0].payload["text"] == "work"
        await engine.plugins.command(sid, "batch", "stop")
        assert query.get_run(sid, run.run_id).termination_reason == "aborted"
        assert query.list_queued_inputs(sid)[0].payload["text"] == "work"


@pytest.mark.parametrize("inline", [True, False])
async def test_plugin_provider_respects_inline_system_projection(inline):
    from ouro.adapters.plugins.bridge import Provider
    from ouro.app.context.inspection import projection_options
    from ouro.kernel.context import ModelRequestHeader, PreparedRequest
    from ouro.kernel.message import MessageRecord, context_frames
    from ouro.kernel.ports.provider import ModelMetadata

    received = []

    async def handler(request):
        from ouro.sdk.plugins import Chunk

        received.extend(request.messages)
        yield Chunk("done")

    provider = Provider(
        handler, ModelMetadata("test", "example", supports_inline_system_messages=inline), {}
    )
    request = PreparedRequest(
        ModelRequestHeader("req", "example", projection_options(provider)),
        "",
        context_frames((MessageRecord("user", "go"), MessageRecord("harness", "notice"))),
    )
    async for _ in provider.stream(request):
        pass
    assert received[-1]["role"] == ("system" if inline else "user")


async def test_archived_session_reopens_on_admission_and_settings_change(tmp_path):
    from ouro.kernel.session import QueuedInput, SessionFork, SessionMeta, SessionUiMeta

    async with build_engine(tmp_path) as engine:
        sessions = engine.sessions
        sid = sessions.create(SessionMeta(), SessionUiMeta(archived=True)).meta.session_id
        item = QueuedInput({"text": "New question"})
        await sessions.enqueue(sid, item)
        assert not sessions.get(sid).ui.archived
        sessions.archive(sid)
        await sessions.enqueue(sid, item)
        assert sessions.get(sid).ui.archived
        sessions.update_meta(sid, {"unattended": True})
        assert not sessions.get(sid).ui.archived
        side, _ = sessions.fork(SessionFork(sid, None, kind="side"))
        side_id = side.meta.session_id
        sessions.archive(side_id)
        with engine.events.subscribe(sid, {}, include_deltas=False) as updates:
            assert (await asyncio.wait_for(updates.get(), timeout=1)).kind == "snapshot"
            sessions.update_meta(side_id, {"unattended": True})
            event = await asyncio.wait_for(updates.get(), timeout=1)
            assert event.kind == "agents"
        assert not sessions.get(side_id).ui.archived
