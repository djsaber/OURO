from threading import Event

import pytest

from ouro.kernel.errors import ConfigError
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.preferences import TuiPreferencesStore
from ouro.tui.terminal.theme import TUI_THEMES
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.transcript import project_transcript_entries
from ouro.tui.workspace.conversation.view import ConversationView
from tests.tui.helpers import (
    attachment_history,
    choose_menu,
    run_ready_app,
    seed_child,
    wait_for_screen,
    wait_until,
)


@pytest.mark.parametrize("prompt", ["", "Read this file"])
async def test_revealing_attachment_notices_preserves_file_labels_and_user_targets(
    prompt, tmp_path
):
    messages = await attachment_history(tmp_path, prompt, "notes.txt")
    results = []
    for enabled in (False, True):
        entries = project_transcript_entries(
            messages,
            (),
            (),
            mutable_tool_call_keys=frozenset(),
            show_harness_messages=enabled,
        )
        assert len([entry for entry in entries if entry.kind == "user"]) == 1
        assert all("notes.txt" in entry.text for entry in entries)
        results.append(entries)
    assert "Source: Session attachment" not in results[0][0].text
    assert "Source: Session attachment" in results[1][0].text


@pytest.mark.parametrize("session_kind", ["main", "subagent", "task"])
async def test_settings_toggle_refreshes_visible_session_and_survives_navigation(
    window_client, tmp_path, session_kind
):
    from ouro.adapters.sqlite import SQLiteStore
    from ouro.kernel.message import MessageRecord as Message
    from ouro.kernel.run import RunRecord
    from ouro.kernel.session import SessionMeta, SessionUiMeta

    root_id, child_id = seed_child(tmp_path)
    with SQLiteStore(tmp_path) as store:
        task = store.ledger.create_session(
            SessionMeta(namespace="task"), SessionUiMeta("Scheduled")
        ).meta
        target_id = {"main": root_id, "subagent": child_id, "task": task.session_id}[session_kind]
        for sid in (root_id, child_id, task.session_id):
            run = store.ledger.start_run(
                sid,
                RunRecord(sid, 0),
                messages=(Message("harness", f"Internal {sid}"), Message("user", f"User {sid}")),
                consumed_input_ids=(),
            )
            store.ledger.finish_run(sid, run.transition("completed"))
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path, configured=True))
    async with run_ready_app(app, size=(100, 34)) as pilot:
        await app.workspace.sessions.open_session(root_id)
        await app.workspace.sessions.show_observed_session(target_id)
        history = app.query_one(ConversationHistory)
        assert not any((entry.kind == "harness") for entry in history.entries)
        controlled_id = app.client.selection.session_id
        await pilot.press("ctrl+p")
        await wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        if session_kind == "subagent":
            assert {choice.label for choice in app.screen._choices} == {
                "Theme",
                "Display",
                "Remember drafts",
                "Session grouping",
                "New session",
                "Open session",
                "Keyboard help",
            }
        await choose_menu(pilot, "Display", title="DISPLAY")
        menu = app.screen
        assert menu._choices[1].enabled_state is False
        await choose_menu(pilot, "Harness messages")
        await wait_until(
            lambda: any((entry.kind == "harness") for entry in history.entries),
            pilot,
            description="harness messages displayed",
        )
        assert app.screen is menu
        assert app.client.selection.session_id == controlled_id
        assert app.state.session.visible_id == target_id
        assert app.query_one(Composer).disabled is (session_kind == "subagent")
        assert TuiPreferencesStore(tmp_path, themes=TUI_THEMES).load().show_harness_messages
        await pilot.press("escape", "escape")
        for session_id in (root_id, child_id, task.session_id, target_id):
            await app.workspace.sessions.show_observed_session(session_id)
            assert f"Internal {session_id}" in [entry.text for entry in history.entries]
        assert await app.workspace.sessions.set_harness_messages(False)
        for session_id in (root_id, child_id, task.session_id, target_id):
            await app.workspace.sessions.show_observed_session(session_id)
            assert not any((entry.kind == "harness") for entry in history.entries)
        assert await app.workspace.sessions.set_harness_messages(True)

    restarted = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))
    async with run_ready_app(restarted):
        await restarted.workspace.sessions.open_session(target_id)
        assert any(
            (entry.kind == "harness") for entry in restarted.query_one(ConversationHistory).entries
        )


async def test_failed_preference_save_keeps_harness_visibility_unchanged(
    window_client, tmp_path, monkeypatch
):
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))
    async with run_ready_app(app):

        def fail_save(_preferences):
            raise ConfigError("Cannot save preferences")

        monkeypatch.setattr(app.state.display.store, "save", fail_save)
        assert not await app.workspace.sessions.set_harness_messages(True)
        assert not app.state.display.preferences.show_harness_messages
        assert not app.query_one(ConversationView).show_harness_messages


async def test_closing_menu_does_not_interrupt_harness_preference_commit(
    window_client, tmp_path, monkeypatch
):
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))
    entered, release = Event(), Event()
    save = app.state.display.store.save

    def held_save(preferences):
        if preferences.show_harness_messages:
            entered.set()
            assert release.wait(10)
        save(preferences)

    async with run_ready_app(app) as pilot:
        await pilot.press("ctrl+p")
        await wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "Display", title="DISPLAY")
        monkeypatch.setattr(app.state.display.store, "save", held_save)
        try:
            await choose_menu(pilot, "Harness messages")
            await wait_until(entered.is_set, pilot, description="preference write started")
            await pilot.press("escape", "escape")
            assert not isinstance(app.screen, ChoiceScreen)
        finally:
            release.set()
        await wait_until(
            lambda: app.query_one(ConversationView).show_harness_messages,
            pilot,
            description="preference applied after closing menu",
        )
        assert TuiPreferencesStore(tmp_path, themes=TUI_THEMES).load().show_harness_messages
