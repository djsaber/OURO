import asyncio
from contextlib import asynccontextmanager
from datetime import datetime

from textual.geometry import Offset
from textual.selection import Selection

from ouro.kernel.session import SessionMeta, SessionUiMeta
from ouro.providers import FauxProvider
from ouro.serialization.provider import ProviderStreamEvent
from ouro.tui.app import OuroTuiApp
from ouro.tui.terminal.theme import theme_for
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.workspace.composer.queue import QueuedInputPanel
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.tools import ToolActivityRow
from ouro.tui.workspace.conversation.turn import AssistantTurn
from ouro.tui.workspace.conversation.view import ConversationView
from tests.tui.helpers import (
    release_on_exit,
    run_ready_app,
    wait_for_screen,
    wait_for_worker_group,
    wait_until,
)
from tests.tui.test_tasks import choose, schedule_now, task_windows


class LiveToolProvider:
    provider_id = "faux"

    def __init__(self):
        self.turns = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.deltas = asyncio.Queue()

    async def stream(self, *, model, messages, system_prompt="", tools=None, request_context=None):
        self.turns += 1
        if self.turns == 1:
            yield ProviderStreamEvent(
                type="reasoning_delta", reasoning_content="Inspect the workspace."
            )
            yield ProviderStreamEvent(type="text_delta", text="Before tool.")
            yield ProviderStreamEvent.from_tool_call(
                {"id": "call_probe", "name": "Read", "arguments": {"path": "evidence.txt"}}
            )
            yield ProviderStreamEvent(type="done")
            return
        while True:
            event = await self.deltas.get()
            yield event
            if event.type == "done":
                return

    def text(self, value):
        self.deltas.put_nowait(ProviderStreamEvent(type="text_delta", text=value))


def visible_text(app):
    return app.query_one(ConversationHistory).rendered_text + app.query_one(AssistantTurn).source


async def visible(pilot, app, text):
    await wait_until(
        lambda: text in visible_text(app), pilot, description=f"attached transcript: {text}"
    )


@asynccontextmanager
async def live_tool_windows(home, monkeypatch):
    provider = LiveToolProvider()
    (home / "evidence.txt").write_text("Inspected.", encoding="utf8")
    async with task_windows(home, provider) as (engine, owner), release_on_exit(provider.release):
        runtime = engine.runs.pipeline.tools.runtime
        invoke = runtime._invoke

        async def gated(session, tool, call, answer):
            if call.tool_name == "Read":
                provider.started.set()
                await provider.release.wait()
            return await invoke(session, tool, call, answer)

        monkeypatch.setattr(runtime, "_invoke", gated)
        try:
            yield provider, engine, owner
        finally:
            provider.release.set()
            provider.deltas.put_nowait(ProviderStreamEvent(type="done"))


async def test_two_tuis_follow_tools_and_consecutive_runs_without_duplicate_summaries(
    tmp_path, monkeypatch
):
    async with live_tool_windows(tmp_path, monkeypatch) as (provider, engine, owner):
        sid = (
            await owner.request(
                "POST", "/v1/sessions", title="Two TUI observers", workspace=str(tmp_path)
            )
        )["meta"]["session_id"]
        url = f"/v1/sessions/{sid}"
        handle = await owner.request("POST", url + "/inputs", payload={"text": "Inspect"})
        await asyncio.wait_for(provider.started.wait(), 5)
        first, second = OuroTuiApp(home=tmp_path), OuroTuiApp(home=tmp_path)
        async with (
            run_ready_app(first, size=(100, 30)) as first_pilot,
            run_ready_app(second, size=(100, 30)) as second_pilot,
        ):
            for app in (first, second):
                await app.workspace.sessions.open_session(sid)
                assert app.state.session.projection.activity.activity == "executing_tools"
                assert app.state.session.projection.activity.tool_calls[0].started_at is not None
            provider.release.set()
            run_ids = []
            for index, text in enumerate(("First shared answer.", "Second shared answer.")):
                if index:
                    handle = await owner.request(
                        "POST", url + "/inputs", payload={"text": "Continue"}
                    )
                provider.text(text)
                provider.deltas.put_nowait(ProviderStreamEvent(type="done"))
                result = await asyncio.wait_for(owner.follow_input(sid, handle["input_id"]), 5)
                rid = result["run"]["run_id"]
                run_ids.append(rid)
                for app, pilot in ((first, first_pilot), (second, second_pilot)):
                    await wait_until(
                        lambda app=app, n=index + 1: (
                            sum(
                                entry.kind == "run"
                                for entry in app.query_one(ConversationHistory).entries
                            )
                            == n
                        ),
                        pilot,
                        description="completed run and its summary observed",
                    )
                    assert app.state.session.projection.activity.status == "completed"
                    assert app.state.session.projection.activity.run_id == rid
                    await visible(pilot, app, text)
                    assert visible_text(app).count(text) == 1
                    entries = app.query_one(ConversationHistory).entries
                    assert [e.run.run_id for e in entries if e.kind == "run"] == run_ids
                    assert not app.query_one(ConversationView)._tools
                    [tool] = [e.tool for e in entries if e.tool]
                    messages = (await owner.request("GET", url + "/messages"))["messages"]
                    [receipt] = [m for m in messages if m["role"] == "tool_result"]
                    assert tool.started_at == datetime.fromisoformat(
                        receipt["content"][0]["started_at"]
                    )
                    assert tool.ended_at == datetime.fromisoformat(
                        receipt["content"][0]["result"]["ended_at"]
                    )
            assert provider.turns == 3
            assert engine.sessions.get(sid).state.active_run_id is None


async def test_queue_changes_preserve_live_selection_and_following_text(tmp_path, monkeypatch):
    async with live_tool_windows(tmp_path, monkeypatch) as (provider, _, owner):
        session = await owner.request("POST", "/v1/sessions", workspace=str(tmp_path))
        sid = session["meta"]["session_id"]
        inputs = f"/v1/sessions/{sid}/inputs"
        receipt = await owner.request("POST", inputs, payload={"text": "Inspect"})
        await asyncio.wait_for(provider.started.wait(), 5)
        app = OuroTuiApp(home=tmp_path)
        async with run_ready_app(app) as pilot:
            await app.workspace.sessions.open_session(sid)
            provider.release.set()
            provider.text("First part. ")
            await visible(pilot, app, "First part.")
            panel = app.query_one(QueuedInputPanel)
            turn = app.query_one(AssistantTurn)
            selection = Selection.from_offsets(Offset(0, 0), Offset(5, 0))
            app.screen.selections = {turn.tail: selection}
            queued = await owner.request("POST", inputs, payload={"text": "Next"})
            await wait_until(lambda: bool(panel.inputs), pilot, description="queued follow-up")
            assert panel.inputs[0].input_id == queued["input_id"]
            assert turn.tail.text_selection == selection
            await owner.request("DELETE", inputs + "/" + queued["input_id"])
            await wait_until(lambda: not panel.inputs, pilot, description="queue cleared")
            provider.text("Second part.")
            await visible(pilot, app, "First part. Second part.")
            assert turn.source == "First part. Second part."
            assert turn.tail.text_selection == selection
            provider.deltas.put_nowait(ProviderStreamEvent(type="done"))
            await asyncio.wait_for(owner.follow_input(sid, receipt["input_id"]), 5)


async def test_task_owned_by_another_runtime_streams_through_tools_and_session_switches(
    tmp_path, monkeypatch
):
    async with live_tool_windows(tmp_path, monkeypatch) as (provider, engine, owner):
        task = schedule_now(engine, tmp_path, "Inspect and report", title="Shared background task")
        await asyncio.wait_for(provider.started.wait(), 5)
        task = engine.tasks.store.get_task(task.task_id)
        app = OuroTuiApp(home=tmp_path)
        async with run_ready_app(app, size=(120, 40)) as pilot:
            assert app.query_one(ConversationView).showing_welcome
            await pilot.press("ctrl+t")
            await wait_for_screen(app, ChoiceScreen, title="TASKS")
            await choose(pilot, app, "Shared background task")
            await wait_for_screen(
                app,
                ChoiceScreen,
                title=theme_for(app).section_separator.join(("TASK", "Shared background task")),
            )
            await choose(pilot, app, "History")
            await wait_for_screen(
                app,
                ChoiceScreen,
                title=theme_for(app).section_separator.join(("TASK HISTORY", "LATEST 50")),
            )
            selection_group = f"choice-selection-{id(app.screen)}"
            await pilot.press("enter")
            await wait_for_worker_group(app, pilot, group=selection_group)
            await visible(pilot, app, "Before")
            assert app.state.session.projection.session_id == task.session_id
            assert app.state.session.projection.activity.activity == "executing_tools"

            provider.release.set()
            provider.text("Live delta. ")
            await visible(pilot, app, "Live")
            assert app.state.session.projection.activity.status == "running"
            assert app.state.session.projection.activity.activity == "streaming_text"

            other = (await owner.request("POST", "/v1/sessions", title="Other session"))["meta"][
                "session_id"
            ]
            previous = app.state.session.observation
            await app.workspace.sessions.open_session(other)
            assert previous.closed
            async with owner.stream(task.session_id) as events:
                await anext(events)
                provider.text("While away. ")
                async with asyncio.timeout(5):
                    async for event in events:
                        if (
                            event["kind"] == "text_delta"
                            and event["payload"]["text"] == "While away. "
                        ):
                            break
            assert "While" not in visible_text(app)
            await app.workspace.sessions.open_session(task.session_id)
            await visible(pilot, app, "While")
            provider.text("After return.")
            await visible(pilot, app, "After")
            assert app.state.session.projection.activity.status == "running"

            provider.deltas.put_nowait(ProviderStreamEvent(type="done"))
            await wait_until(
                lambda: app.state.session.projection.activity.status == "completed",
                pilot,
                description="background task completion observed",
            )
            for text in ("Live", "While", "After"):
                await visible(pilot, app, text)
            assert provider.turns == 2


async def test_withdrawn_run_fact_does_not_append_a_summary_to_current_history(tmp_path):
    async with task_windows(tmp_path, FauxProvider()) as (engine, client):
        sid = engine.sessions.create(SessionMeta(), SessionUiMeta("Withdrawn work")).meta.session_id
        url = f"/v1/sessions/{sid}"
        for text in ("Keep this work", "Withdraw this work"):
            receipt = await client.request("POST", url + "/inputs", payload={"text": text})
            await client.follow_input(sid, receipt["input_id"])
        page = engine.sessions.query.list_messages(sid)
        cut = next(m for m in page.messages if m.text == "Withdraw this work")
        engine.sessions.truncate(sid, cut.message_id, page.messages[-1].message_id)
        app = OuroTuiApp(home=tmp_path)
        async with run_ready_app(app, size=(100, 30)) as pilot:
            await app.workspace.sessions.open_session(sid)
            entries = app.query_one(ConversationHistory).entries
            assert "Withdraw this work" not in visible_text(app)
            assert not any(e.run_id == cut.run_id for e in entries)
            await app.workspace.sessions.open_session(sid)
            await pilot.pause()
            assert app.query_one(ConversationHistory).entries == entries


async def test_child_business_error_survives_provider_failure_and_reopening(tmp_path):
    child_ready = asyncio.Event()
    release_child = asyncio.Event()

    class ChildWire:
        provider_id = "faux"

        async def stream(self, *, messages, **options):
            child = any(m.semantic_tag == "delegated-task" for m in messages)
            if any(m.role == "tool_result" for m in messages):
                if child:
                    yield ProviderStreamEvent(type="error", error="Child provider failed")
                else:
                    yield ProviderStreamEvent(type="text_delta", text="Parent finished.")
            elif child:
                child_ready.set()
                await release_child.wait()
                yield ProviderStreamEvent.from_tool_call(
                    {
                        "id": "child-write",
                        "name": "Write",
                        "arguments": {
                            "path": str(tmp_path),
                            "content": "Cannot overwrite a directory.",
                        },
                    }
                )
            else:
                yield ProviderStreamEvent.from_tool_call(
                    {
                        "id": "spawn",
                        "name": "SpawnAgent",
                        "arguments": {
                            "agent_id": "general",
                            "execution_mode": "sync",
                            "task": "Read system information",
                            "description": "Record a tool failure.",
                        },
                    }
                )
            yield ProviderStreamEvent(type="done")

    async with task_windows(tmp_path, ChildWire()) as (engine, owner):
        sid = engine.sessions.create(
            SessionMeta(workspace=str(tmp_path)), SessionUiMeta()
        ).meta.session_id
        await owner.request(
            "POST", f"/v1/sessions/{sid}/inputs", payload={"text": "Prepare a delegation"}
        )
        await asyncio.wait_for(child_ready.wait(), 5)
        [link] = engine.agents.relations.list_delegations(sid)
        child_id = link.child_session_id
        release_child.set()
        app = OuroTuiApp(home=tmp_path)
        async with run_ready_app(app, size=(120, 40)) as pilot:
            await app.workspace.sessions.open_session(child_id)
            await wait_until(
                lambda: (
                    app.state.session.projection.activity.status
                    in {"waiting_approval", "failed", "completed"}
                ),
                pilot,
                description="child approval",
            )
            assert app.state.session.projection.activity.status == "waiting_approval", [
                m.content[0]["result"]
                for m in engine.sessions.query.list_messages(child_id).messages
                if m.role == "tool_result"
            ]
            rid = engine.sessions.get(child_id).state.active_run_id
            [call] = engine.sessions.query.get_active_tool_batch(child_id, rid).calls
            run = await engine.answer_call(
                child_id,
                rid,
                call.batch_id,
                call.tool_call_id,
                call.attempt,
                {"approved": True},
                wait_id=call.wait_id,
            )
            assert run.termination_reason == "failed"
            await wait_until(
                lambda: app.state.session.projection.activity.status == "failed",
                pilot,
                description="failed child",
            )
            for reopen in (False, True):
                if reopen:
                    await app.workspace.sessions.open_session(sid)
                    await app.workspace.sessions.open_session(child_id)
                await pilot.pause()
                tools = [e.tool for e in app.query_one(ConversationHistory).entries if e.tool]
                assert tools and all(tool.status == "completed" and tool.is_error for tool in tools)
                assert app.state.session.projection.activity.tool_calls == ()
                assert not app.query_one(ConversationView)._tools
                assert not list(app.query(ToolActivityRow))
                assert "Write" in visible_text(app)
                assert app.state.session.projection.activity.activity == "failed"


async def test_render_failure_during_live_handoff_keeps_observation(
    tmp_path, window_client, monkeypatch
):
    import ouro.tui.workspace.conversation.layout as layout
    from tests.tui.app.providers import BlockingStreamProvider

    provider = BlockingStreamProvider()
    app = OuroTuiApp(client=await window_client(tmp_path, wire=provider, configured=True))
    failed = asyncio.Event()

    def fail(*args, **kwargs):
        raise ValueError("invalid layout")

    async with run_ready_app(app) as pilot, release_on_exit(provider.release):
        await pilot.press(*"stream", "enter")
        await visible(pilot, app, "first")
        history = app.query_one(ConversationHistory)
        await history.wait_until_rendered()
        observation = app.state.session.observation
        with monkeypatch.context() as patch:
            patch.setattr(layout, "_render_entry_requests", fail)
            patch.setattr(history, "notify", lambda *a, **kw: failed.set())
            provider.release.set()
            await asyncio.wait_for(failed.wait(), 5)
        await wait_until(
            lambda: app.state.session.projection.activity.status == "completed",
            pilot,
            description="run completion survives history layout failure",
        )
        assert app.state.session.observation is observation and not observation.closed
        await pilot.press(*"next", "enter")
        await wait_until(
            lambda: "next" in history.rendered_text,
            pilot,
            description="next input on the same stream",
        )
