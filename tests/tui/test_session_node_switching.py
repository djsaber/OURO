import asyncio

import pytest

from ouro.adapters.sqlite import SQLiteStore
from ouro.serialization.input import InputAttachment, InputContent, InputSkillReference
from ouro.tui.app import OuroTuiApp
from ouro.tui.ui.widgets import ActivityIndicator
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.navigation import SessionNavigationPanel
from tests.tui.app.providers import MultiChildStreamingProvider
from tests.tui.helpers import (
    release_on_exit,
    run_ready_app,
    seed_child,
    visible_label,
    wait_for_events,
    wait_for_worker_group,
    wait_until,
)


@pytest.mark.parametrize("finish_at_child", [False, True])
async def test_rapid_session_node_navigation_lands_on_the_final_target(
    window_client, tmp_path, finish_at_child
):
    root_id, child_id = seed_child(tmp_path)
    client = await window_client(tmp_path)
    app = OuroTuiApp(home=tmp_path, client=client)
    async with run_ready_app(app) as pilot:
        await app.workspace.sessions.open_session(root_id)
        panel = app.query_one(SessionNavigationPanel)
        for _ in range(10):
            app.action_node(1)
            assert panel.selected_session_id == child_id
            await asyncio.sleep(0)
            app.action_node(-1)
            assert panel.selected_session_id == root_id
            await asyncio.sleep(0)
        if finish_at_child:
            app.action_node(1)
        await wait_for_worker_group(app, pilot, group="navigation")
        assert app.state.session.visible_id == (child_id if finish_at_child else root_id)
        assert not panel.navigation_active


async def test_input_waiting_on_a_command_returns_to_its_full_draft_after_child_navigation(
    window_client,
    tmp_path,
):
    root_id, child_id = seed_child(tmp_path)
    client = await window_client(tmp_path)
    app = OuroTuiApp(home=tmp_path, client=client, resume_session_id=root_id)
    pending = InputContent(
        text="Review", skills=(InputSkillReference(name="review", text_offset=6),)
    )
    draft = InputContent(
        text="Next", attachments=(InputAttachment(resource_id="r", name="note.txt", text_offset=4),)
    )
    async with run_ready_app(app) as pilot:
        composer = app.query_one(Composer)
        async with app.state.interaction.submission_lock:
            composer.load_input(pending)
            await pilot.press("enter")
            composer.load_input(draft)
            # Keep a second row visible when the child replaces the draft with its placeholder.
            composer.styles.min_height = 5
            app.action_node(1)
            await wait_for_worker_group(app, pilot, group="navigation")
            assert app.state.session.visible_id == child_id
            await pilot.pause()
        await wait_for_worker_group(app, pilot, group="run")
        assert composer.input_content.is_empty
        app.action_node(-1)
        await wait_for_worker_group(app, pilot, group="navigation")
        assert composer.input_content == InputContent(
            text="Next\nReview",
            attachments=draft.attachments,
            skills=(InputSkillReference(name="review", text_offset=11, order=1),),
        )


async def test_repeated_navigation_to_a_loading_child_keeps_it_selected(
    window_client, tmp_path, monkeypatch
):
    root_id, child_id = seed_child(tmp_path)
    client = await window_client(tmp_path)
    app = OuroTuiApp(home=tmp_path, client=client)
    entered = asyncio.Event()
    release = asyncio.Event()
    async with run_ready_app(app) as pilot:
        await app.workspace.sessions.open_session(root_id)
        observe = app.client.observe_session

        async def delayed_observe(session_id, **kwargs):
            entered.set()
            await release.wait()
            return await observe(session_id, **kwargs)

        monkeypatch.setattr(app.client, "observe_session", delayed_observe)
        try:
            app.action_node(1)
            await wait_for_events(entered, pilot=pilot, description="inflight child load")
            for _ in range(10):
                app.action_node(1)
            assert app.query_one(SessionNavigationPanel).selected_session_id == child_id
        finally:
            release.set()
            await wait_for_worker_group(app, pilot, group="navigation")
        assert app.state.session.visible_id == child_id


@pytest.mark.parametrize("yield_before_cancel", [False, True])
async def test_menu_navigation_cancels_pending_switch_and_allows_next_switch(
    window_client, tmp_path, yield_before_cancel
):
    root_id, child_id = seed_child(tmp_path)
    client = await window_client(tmp_path)
    app = OuroTuiApp(home=tmp_path, client=client)
    async with run_ready_app(app) as pilot:
        await app.workspace.sessions.open_session(root_id)
        app.action_node(1)
        if yield_before_cancel:
            for _ in range(5):
                await asyncio.sleep(0)
        app.action_menu("sessions")
        await wait_for_worker_group(app, pilot, group="navigation")
        assert app.state.session.visible_id == root_id
        panel = app.query_one(SessionNavigationPanel)
        assert panel.selected_session_id == root_id
        assert not panel.navigation_active
        await pilot.press("escape")
        app.action_node(1)
        await wait_for_worker_group(app, pilot, group="navigation")
        assert app.state.session.visible_id == child_id


async def test_return_to_visible_session_discards_inflight_load_without_reloading(
    window_client, tmp_path, monkeypatch
):
    root_id, child_id = seed_child(tmp_path)
    client = await window_client(tmp_path)
    app = OuroTuiApp(home=tmp_path, client=client)
    entered = asyncio.Event()
    release = asyncio.Event()
    async with run_ready_app(app) as pilot:
        await app.workspace.sessions.open_session(root_id)
        observe = app.client.observe_session
        observations = []

        async def delayed_observe(session_id, **kwargs):
            observation = await observe(session_id, **kwargs)
            observations.append(observation)
            entered.set()
            await release.wait()
            return observation

        monkeypatch.setattr(app.client, "observe_session", delayed_observe)
        try:
            app.action_node(1)
            await wait_for_events(entered, pilot=pilot, description="prepared child load")
            app.action_node(-1)
        finally:
            release.set()
            await wait_for_worker_group(app, pilot, group="navigation")
        assert len(observations) == 1
        assert observations[0].loaded.snapshot.session.session_id == child_id
        assert observations[0].subscription.closed
        assert app.state.session.visible_id == root_id
        assert "Loading session" not in visible_label(app.query_one(ActivityIndicator))


@pytest.mark.parametrize("destination", ["menu", "welcome", "session"])
async def test_cancelled_child_load_preserves_final_surface_and_draft(
    window_client, tmp_path, monkeypatch, destination
):
    root_id, child_id = seed_child(tmp_path)
    client = await window_client(tmp_path)
    other = (await client.request("POST", "/v1/sessions", title="Final session"))["meta"][
        "session_id"
    ]
    app = OuroTuiApp(home=tmp_path, client=client)
    entered = asyncio.Event()
    release = asyncio.Event()
    subscriptions = []
    async with run_ready_app(app) as pilot:
        await app.workspace.sessions.open_session(root_id)
        composer = app.query_one(Composer)
        composer.load_text("Root draft")
        await pilot.pause()
        app.workspace.inputs.remember_input_draft(None, InputContent(text="Welcome draft"))
        app.workspace.inputs.remember_input_draft(other, InputContent(text="Final draft"))
        install = app.workspace.sessions.install_session_surface

        async def delayed_install(loaded, **kwargs):
            if loaded.snapshot.session.session_id == child_id:
                subscriptions.append(kwargs["subscription"])
                entered.set()
                await release.wait()
            return await install(loaded, **kwargs)

        monkeypatch.setattr(app.workspace.sessions, "install_session_surface", delayed_install)
        try:
            app.action_node(1)
            await wait_for_events(entered, pilot=pilot, description="prepared child before cancel")
            if destination == "welcome":
                app.workspace.history.action_new_session()
            else:
                app.action_menu("sessions")
            await wait_for_worker_group(app, pilot, group="navigation")
            if destination == "session":
                await pilot.press("escape")
                await app.workspace.sessions.open_session(other)
        finally:
            release.set()
            await wait_for_worker_group(app, pilot, group="navigation")
        expected_id = {"menu": root_id, "welcome": None, "session": other}[destination]
        expected_draft = {
            "menu": "Root draft",
            "welcome": "Welcome draft",
            "session": "Final draft",
        }[destination]
        assert subscriptions and all(subscription.closed for subscription in subscriptions)
        assert app.state.session.visible_id == expected_id
        assert app.client.selection.session_id == expected_id
        assert composer.text == expected_draft
        assert not composer.disabled
        assert "Loading session" not in visible_label(app.query_one(ActivityIndicator))
        if destination == "menu":
            await pilot.press("escape")
        await app.workspace.sessions.open_session(root_id)
        assert composer.text == "Root draft"


async def test_late_child_load_cannot_replace_latest_target_or_interrupt_runs_and_draft(
    window_client, tmp_path, monkeypatch
):
    provider = MultiChildStreamingProvider()
    client = await window_client(tmp_path, configured=True, wire=provider)
    app = OuroTuiApp(home=tmp_path, client=client)
    entered = asyncio.Event()
    release = asyncio.Event()
    async with (
        run_ready_app(app) as pilot,
        release_on_exit(release, provider.release_root, *provider.releases.values()),
    ):
        composer = app.query_one(Composer)
        composer.load_text("Start children")
        await pilot.press("enter")
        await wait_for_events(
            provider.root_stream_started,
            *provider.first_chunks.values(),
            pilot=pilot,
            description="root and child streams",
        )
        root_id = app.client.selection.session_id
        await wait_until(
            lambda: len(app.state.session.nodes) == 2,
            pilot,
            description="both navigation nodes",
        )
        panel = app.query_one(SessionNavigationPanel)
        first_id, second_id = panel.visible_related_session_ids
        composer.load_text("Original root draft")
        await pilot.pause()
        install = app.workspace.sessions.install_session_surface
        committed = []
        stale_subscriptions = []

        async def delayed_install(loaded, **kwargs):
            session_id = loaded.snapshot.session.session_id
            if session_id == first_id:
                stale_subscriptions.append(kwargs["subscription"])
                entered.set()
                await release.wait()
            installed = await install(loaded, **kwargs)
            if installed:
                committed.append(session_id)
            return installed

        monkeypatch.setattr(app.workspace.sessions, "install_session_surface", delayed_install)
        app.action_node(1)
        await wait_for_events(entered, pilot=pilot, description="stale first child load")
        composer.load_text("Edited while switching")
        await pilot.pause()
        for _ in range(5):
            app.action_node(1)
            app.action_node(-1)
        app.action_node(1)
        assert app.state.session.visible_id == root_id
        assert not composer.disabled
        release.set()
        await wait_for_worker_group(app, pilot, group="navigation")
        assert committed == [second_id]
        assert stale_subscriptions and all(item.closed for item in stale_subscriptions)
        assert app.state.session.visible_id == second_id
        assert app.client.selection.session_id == root_id
        assert not composer.attachments_enabled
        with SQLiteStore(tmp_path) as store:
            runs = {
                session_id: store.query.get_session(session_id).state.active_run_id
                for session_id in (root_id, first_id, second_id)
            }
            assert all(runs.values())
            provider.release_root.set()
            for child_release in provider.releases.values():
                child_release.set()
            await wait_until(
                lambda: all(
                    store.query.get_run(session_id, run_id).status == "completed"
                    for session_id, run_id in runs.items()
                ),
                pilot,
                description="all Agent runs complete after rapid navigation",
            )
        assert app.state.session.visible_id == second_id
        app.workspace.history.navigate_to_session_node(root_id)
        await wait_for_worker_group(app, pilot, group="navigation")
        assert app.state.session.visible_id == root_id
        assert composer.text == "Edited while switching"
        assert not composer.disabled
        assert app.workspace.inputs.drafts.draft_for(root_id) == "Edited while switching"


async def test_child_allows_display_commands_but_cannot_invoke_parent_plugin(
    window_client, tmp_path, monkeypatch
):
    root, child = seed_child(tmp_path)
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))
    calls = []

    async def execute(*args, **kwargs):
        calls.append(args)

    async with run_ready_app(app) as pilot:
        await app.workspace.sessions.open_session(child)
        monkeypatch.setattr(app.client.sessions, "execute_plugin_command", execute)
        await app.workspace.commands.dispatch_command("/goal stop")
        expanded = app.state.display.preferences.reasoning_expanded
        composer = app.query_one(Composer)
        composer.load_text("/thoughts " + ("collapse" if expanded else "expand"))
        await pilot.press("enter")
        await wait_for_worker_group(app, pilot, group="composer-command")
        assert app.state.display.preferences.reasoning_expanded is not expanded
        assert not calls and app.state.session.session_id == root


async def test_failed_mount_clears_loading_indicator(window_client, tmp_path, monkeypatch):
    root, child = seed_child(tmp_path)
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))
    async with run_ready_app(app) as pilot:
        await app.workspace.sessions.open_session(root)

        async def fail(*args, **kwargs):
            raise ValueError("render failed")

        monkeypatch.setattr(app.window.conversation, "load_transcript", fail)
        with pytest.raises(ValueError, match="render failed"):
            await app.workspace.sessions.open_session(child)
        await pilot.pause()
        assert "Loading session" not in visible_label(app.query_one(ActivityIndicator))
        assert app.window.state.session.visible_id == root
        assert app.window.state.session.allows("submit")


@pytest.mark.parametrize("failure", [False, True])
async def test_inflight_refresh_survives_abandoned_switch(
    window_client, tmp_path, monkeypatch, failure
):
    root, child = seed_child(tmp_path)
    client = await window_client(tmp_path)
    app = OuroTuiApp(home=tmp_path, client=client)
    entered, release = asyncio.Event(), asyncio.Event()
    async with run_ready_app(app) as pilot:
        await app.workspace.sessions.open_session(root)
        load = app.client.load_observation_snapshot

        async def blocked(snapshot):
            if snapshot.session.session_id == root:
                entered.set()
                await release.wait()
            return await load(snapshot)

        monkeypatch.setattr(app.client, "load_observation_snapshot", blocked)
        try:
            await client.request("PATCH", f"/v1/sessions/{root}/meta", reasoning={})
            await wait_for_events(entered, pilot=pilot, description="in-flight root refresh")
            if failure:

                async def fail(session_id):
                    raise ValueError("target unavailable")

                monkeypatch.setattr(app.client, "observe_session", fail)
                with pytest.raises(ValueError, match="target unavailable"):
                    await app.workspace.sessions.open_session(child)
            else:
                app.action_node(1)
                app.action_node(-1)
                await wait_for_worker_group(app, pilot, group="navigation")
        finally:
            release.set()
        await client.request(
            "PATCH", f"/v1/sessions/{root}/ui", title="Still live", title_source="user"
        )
        await wait_until(
            lambda: app.state.session.title == "Still live", pilot, description="later SSE metadata"
        )
