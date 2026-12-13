import asyncio
from dataclasses import replace

from ouro.providers import FauxProvider
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.models import (
    EventRecord,
    PendingInteraction,
    RuntimeToolCallActivity,
    SessionObservationBatch,
)
from ouro.tui.runtime.stream import SessionProjection
from ouro.tui.workspace.conversation.view import ConversationView
from tests.tui.helpers import release_on_exit, run_ready_app
from tests.tui.test_state import snapshot


async def test_interaction_read_cannot_clear_a_new_primary_approval(
    window_client, tmp_path, monkeypatch
):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True, wire=FauxProvider()))
    entered, release = asyncio.Event(), asyncio.Event()

    async def read():
        entered.set()
        await release.wait()
        return ()

    async with run_ready_app(app), release_on_exit(release):
        projection = SessionProjection(snapshot())
        app.state.session.projection = projection
        monkeypatch.setattr(app.client.sessions, "agent_interactions", read)
        app.workspace.interactions.refresh_interaction(refresh_agents=True)
        await asyncio.wait_for(entered.wait(), 5)
        pending = PendingInteraction("approval", "run_test", "call", "Read", "ses_test", "batch", 1)
        projection = SessionProjection(
            snapshot("suspended", suspend_reason="approval", pending_interactions=(pending,))
        )
        app.state.session.projection = projection
        app.workspace.interactions.refresh_interaction()
        assert app.state.interaction.pending == projection.pending_interaction
        task = app.workspace.interactions.runner.wait()
        release.set()
        await task
        assert app.state.interaction.pending == projection.pending_interaction


async def test_text_frames_reuse_interactions_and_notifications_coalesce(
    window_client, tmp_path, monkeypatch
):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True, wire=FauxProvider()))
    entered, release = asyncio.Event(), asyncio.Event()
    reads = 0
    interaction = PendingInteraction(
        kind="approval",
        delegation_id="delegation",
        agent_name="Agent",
        session_id="child",
        run_id="child_run",
        tool_call_id="call",
        tool_name="Read",
        batch_id="batch",
        attempt=1,
    )

    async def read():
        nonlocal reads
        reads += 1
        entered.set()
        await release.wait()
        return (interaction,)

    async with run_ready_app(app), release_on_exit(release):
        app.state.session.projection = SessionProjection(snapshot())
        monkeypatch.setattr(app.client.sessions, "agent_interactions", read)
        app.workspace.interactions.refresh_interaction(refresh_agents=True)
        await asyncio.wait_for(entered.wait(), 5)
        for _ in range(20):
            app.workspace.interactions.request_agent_interactions()
        task = app.workspace.interactions.runner.wait()
        release.set()
        await task
        assert reads == 2
        assert app.state.interaction.pending.is_subagent
        session = await app.client.sessions.engine.request("POST", "/v1/sessions")
        observation = await app.client.observe_session(session["meta"]["session_id"])
        subscription = observation.subscription
        app.state.session.observation = subscription
        for sequence in range(1, 6):
            await app.workspace.sessions.present_observation_events(
                subscription,
                SessionObservationBatch(
                    session_id="ses_test",
                    history_epoch=0,
                    events=(
                        EventRecord(
                            session_id="ses_test",
                            run_id="run_test",
                            sequence=sequence,
                            payload={"text": "next "},
                            kind="text_delta",
                        ),
                    ),
                ),
            )
        assert app.state.session.projection.assistant_text == "next " * 5
        assert reads == 2
        assert app.state.interaction.pending.tool_call_id == "call"


async def test_interaction_read_is_discarded_after_selection_changes(
    window_client, tmp_path, monkeypatch
):
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True, wire=FauxProvider()))
    entered, release = asyncio.Event(), asyncio.Event()

    async def read():
        entered.set()
        await release.wait()
        return ()

    async with run_ready_app(app), release_on_exit(release):
        app.state.session.projection = SessionProjection(snapshot())
        monkeypatch.setattr(app.client.sessions, "agent_interactions", read)
        app.workspace.interactions.request_agent_interactions()
        await asyncio.wait_for(entered.wait(), 5)
        cached_projection = app.state.interaction.projection
        state = snapshot()
        current = SessionProjection(
            replace(state, session=replace(state.session, session_id="new", root_session_id="new"))
        )
        app.state.session.projection = current
        task = app.workspace.interactions.runner.wait()
        release.set()
        await task
        assert app.state.interaction.projection is cached_projection


async def test_tool_animation_reuses_static_content(window_client, tmp_path, monkeypatch):
    import ouro.tui.workspace.conversation.tools as tools

    app = OuroTuiApp(client=await window_client(tmp_path, configured=True, wire=FauxProvider()))
    calls = 0
    original = tools.present_tool

    def present(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    async with run_ready_app(app):
        monkeypatch.setattr(tools, "present_tool", present)
        tool = RuntimeToolCallActivity(
            id="write",
            name="Write",
            status="running",
            index=0,
            arguments={"path": "out.txt", "content": "line\n" * 100000},
        )
        conversation = app.query_one(ConversationView)
        await conversation.sync_tools((tool,))
        row = conversation.query_one(tools.ToolActivityRow)
        calls = 0
        for _ in range(20):
            row._tick()
        assert calls == 0
        assert "+100000" in row.render().plain
        row.apply_tool(replace(tool, arguments={"path": "out.txt", "content": "new"}))
        assert calls == 1
        assert "+1 line" in row.render().plain
