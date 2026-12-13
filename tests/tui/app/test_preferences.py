import asyncio
import threading
from pathlib import Path

import pytest
from textual.widgets import OptionList

import ouro.tui.workspace.conversation.layout as conversation_history
from ouro.kernel.errors import PersistenceError
from ouro.kernel.message import MessageRecord
from ouro.kernel.values import now
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.preferences import TuiPreferences, TuiPreferencesStore
from ouro.tui.terminal.theme import TUI_THEMES
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.workflows.sessions import _session_choices
from ouro.tui.workspace.composer.drafts import TuiInputDrafts, TuiInputDraftStore
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.popup import CommandPopup
from ouro.tui.workspace.conversation.history import ConversationHistory
from ouro.tui.workspace.conversation.transcript import project_transcript_entries
from ouro.tui.workspace.conversation.turn import AssistantTurn
from ouro.tui.workspace.conversation.view import ConversationView
from tests.tui.helpers import (
    choose_menu,
    current_menu,
    run_ready_app,
    wait_for_history_render,
    wait_for_workers,
)
from tests.tui.helpers import wait_for_screen as _wait_for_screen
from tests.tui.helpers import wait_until as _wait_until


async def test_session_choices_distinguish_forks_from_the_source(
    tmp_path: Path, window_client
) -> None:
    client = await window_client(tmp_path)
    source = await client.request("POST", "/v1/sessions", title="Shared title")
    sid = source["meta"]["session_id"]
    fork = await client.request("POST", f"/v1/sessions/{sid}/fork")
    app = OuroTuiApp(client=client)
    async with run_ready_app(app):
        choices = {
            choice.value: choice
            for choice in _session_choices(await app.client.sessions.list_sessions())
        }
    assert choices[sid].label == "Shared title"
    label = choices[fork["session"]["meta"]["session_id"]].label
    assert "forked" in label and "Shared title" in label


@pytest.mark.asyncio
async def test_thought_display_command_applies_to_history_and_live_output_and_persists(
    window_client,
    tmp_path: Path,
) -> None:
    message = MessageRecord(
        message_id="answer",
        created_at=now(),
        role="assistant",
        content="Final answer",
        seq=1,
        reasoning_text="Historical private thought",
    )
    preferences = TuiPreferencesStore(tmp_path, themes=TUI_THEMES)
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        conversation = app.query_one(ConversationView)
        await conversation.load_transcript(project_transcript_entries((message,)))
        await wait_for_history_render(pilot)
        history = conversation.query_one(ConversationHistory)
        assert "+ Thought" in history.rendered_text
        assert "Historical private thought" not in history.rendered_text
        collapsed_lines = history.rendered_text.splitlines()
        collapsed_thought = next(
            index for index, line in enumerate(collapsed_lines) if line.strip() == "+ Thought"
        )
        collapsed_answer = next(
            index for index, line in enumerate(collapsed_lines) if line.strip() == "Final answer"
        )
        assert collapsed_thought < collapsed_answer

        await pilot.press("slash", *"thoughts", "enter")
        await pilot.pause()
        popup = app.query_one(CommandPopup)
        assert popup.argument_command is not None
        assert popup.argument_command.name == "/thoughts"
        assert popup.selected_argument is not None
        assert popup.selected_argument.value == "expand"

        await pilot.press("enter")
        await _wait_until(
            lambda: "Historical private thought" in history.rendered_text,
            pilot,
            description="thinking display applied to history",
        )
        assert app.query_one(Composer).text == ""
        assert "- Thought" in history.rendered_text
        assert "Historical private thought" in history.rendered_text
        assert preferences.load().reasoning_expanded is True

        await conversation.append_reasoning("Live private thought")
        live_reasoning = app.query_one(AssistantTurn).reasoning
        assert live_reasoning.text == "Live private thought"
        assert live_reasoning.expanded is True

        await app.workspace.commands.dispatch_command("/thoughts collapse")
        await pilot.pause()
        assert "Historical private thought" not in history.rendered_text
        assert live_reasoning.expanded is False
        assert live_reasoning.label.render().plain.startswith("+ Thinking")

        await conversation.append_assistant("Live final answer")
        await pilot.pause()
        assert app.query_one(AssistantTurn).tail.text == "Live final answer"

        app.workspace.actions.themes.request_tui_theme("blossom")
        await wait_for_workers(
            app, [worker for worker in app.workers if worker.name == "tui-theme-switch"]
        )
        assert preferences.load() == TuiPreferences(
            theme="blossom",
            reasoning_expanded=False,
            recent_workspaces=(str(Path.cwd()),),
        )

    restarted = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))
    async with run_ready_app(restarted, size=(100, 32)) as pilot:
        await pilot.pause()
        conversation = restarted.query_one(ConversationView)
        await conversation.load_transcript(project_transcript_entries((message,)))
        await wait_for_history_render(pilot)
        history = conversation.query_one(ConversationHistory)
        assert "Historical private thought" not in history.rendered_text

        await restarted.workspace.commands.dispatch_command("/thoughts expand")
        await pilot.pause()
        assert "Historical private thought" in history.rendered_text
        assert preferences.load().reasoning_expanded is True


@pytest.mark.asyncio
async def test_preference_writes_run_outside_the_event_loop_thread(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)):
        writer_threads: list[int] = []
        save_preferences = app.state.display.store.save

        def record_save(preferences: TuiPreferences) -> None:
            writer_threads.append(threading.get_ident())
            save_preferences(preferences)

        monkeypatch.setattr(app.state.display.store, "save", record_save)
        event_loop_thread = threading.get_ident()
        app.workspace.actions.themes.request_tui_theme("blossom")
        saving = next(worker for worker in app.workers if worker.name == "tui-theme-switch")
        await saving.wait()

        assert writer_threads
        assert event_loop_thread not in writer_threads
        assert app.state.display.store.load().theme == "blossom"
        assert app.tui_theme == TUI_THEMES["blossom"]


@pytest.mark.asyncio
@pytest.mark.parametrize("theme_id", ["burgundy", "crimson", "coral", "olive", "celeste"])
async def test_theme_selection_and_saturation_persist_without_committing_preview(
    window_client, tmp_path: Path, theme_id: str
):
    preferences = TuiPreferencesStore(tmp_path, themes=TUI_THEMES)
    app = OuroTuiApp(client=await window_client(tmp_path))
    async with run_ready_app(app) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "Theme", title="THEME")
        menu = current_menu(app)
        assert tuple(
            choice.value for choice in menu._choices if choice.group == "Theme color"
        ) == tuple(TUI_THEMES)
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index(theme_id)
        await pilot.pause()
        assert app.tui_theme == TUI_THEMES["original"]
        assert preferences.load().theme == "original"

        await pilot.press("enter")
        await _wait_until(
            lambda: (
                preferences.load().theme == theme_id
                and not app.workspace.actions.themes.runner.running
            ),
            pilot,
            description="saved theme selection",
        )
        assert app.screen is menu
        assert app.tui_theme == TUI_THEMES[theme_id]

        await pilot.press("right")
        assert preferences.load().theme_saturation_level == 0
        await pilot.press("enter")
        await _wait_until(
            lambda: (
                preferences.load().theme_saturation_level == 1
                and not app.workspace.actions.themes.runner.running
            ),
            pilot,
            description="saved saturation selection",
        )
        assert app.tui_theme == TUI_THEMES[theme_id].at_saturation_level(1)

    restarted = OuroTuiApp(client=await window_client(tmp_path))
    assert restarted.tui_theme == TUI_THEMES[theme_id].at_saturation_level(1)


@pytest.mark.asyncio
async def test_theme_switch_stays_interactive_coalesces_and_outlives_picker(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "Theme", title="THEME")

        theme_screen = current_menu(app)
        assert isinstance(theme_screen, ChoiceScreen)
        options = theme_screen.query_one(OptionList)
        options.highlighted = options.get_option_index("blossom")
        entered = threading.Event()
        release = threading.Event()
        saved_themes: list[str] = []
        save_preferences = app.state.display.store.save
        event_loop_thread = threading.get_ident()

        def blocking_save(preferences: TuiPreferences) -> None:
            assert threading.get_ident() != event_loop_thread
            saved_themes.append(preferences.theme)
            if len(saved_themes) == 1:
                entered.set()
                release.wait()
            save_preferences(preferences)

        monkeypatch.setattr(app.state.display.store, "save", blocking_save)
        try:
            await pilot.press("enter")
            await _wait_until(entered.is_set, pilot, description="theme save blocked")
            choices = {choice.value: choice for choice in theme_screen._choices}
            assert choices["blossom"].loading is True
            assert choices["coral"].loading is False
            assert app.tui_theme == TUI_THEMES["original"]

            options.highlighted = options.get_option_index("coral")
            await pilot.press("enter")
            await pilot.pause()
            choices = {choice.value: choice for choice in theme_screen._choices}
            assert choices["blossom"].loading is False
            assert choices["coral"].loading is True
            assert app.tui_theme == TUI_THEMES["original"]

            reasoning_update = asyncio.create_task(app.window.set_reasoning_expanded("expand"))
            await pilot.pause()
            assert reasoning_update.done() is False

            await pilot.press("escape")
            await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
            assert app.screen is theme_screen
            assert theme_screen.page_title == "ACTIONS"
            await pilot.press("escape")
            await pilot.pause()
            assert app.screen is not theme_screen
            assert app.workspace.actions.themes.runner.running is True
        finally:
            release.set()

        await _wait_until(
            lambda: not app.workspace.actions.themes.runner.running,
            pilot,
            description="coalesced background theme switch",
        )
        assert await reasoning_update is True
        assert saved_themes[0] == "blossom"
        assert saved_themes[-1] == "coral"
        assert app.tui_theme == TUI_THEMES["coral"]
        stored_preferences = TuiPreferencesStore(tmp_path, themes=TUI_THEMES).load()
        assert stored_preferences.theme == "coral"
        assert stored_preferences.reasoning_expanded is True


@pytest.mark.asyncio
async def test_theme_loading_ends_after_history_reaches_the_new_theme(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))
    message = MessageRecord(
        message_id="answer",
        created_at=now(),
        role="assistant",
        content="```python\nvalue = 1\n```\n",
        seq=1,
    )

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        await app.query_one(ConversationView).load_transcript(
            project_transcript_entries((message,))
        )
        await wait_for_history_render(pilot)
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "Theme", title="THEME")

        theme_screen = current_menu(app)
        assert isinstance(theme_screen, ChoiceScreen)
        options = theme_screen.query_one(OptionList)
        options.highlighted = options.get_option_index("blossom")
        entered = threading.Event()
        release = threading.Event()
        render_entries = conversation_history._render_entry_requests
        event_loop_thread = threading.get_ident()

        def blocking_render(*args, **kwargs):
            assert threading.get_ident() != event_loop_thread
            entered.set()
            release.wait()
            return render_entries(*args, **kwargs)

        monkeypatch.setattr(
            conversation_history,
            "_render_entry_requests",
            blocking_render,
        )
        try:
            await pilot.press("enter")
            await _wait_until(entered.is_set, pilot, description="theme history render blocked")
            await pilot.pause()
            assert app.tui_theme == TUI_THEMES["blossom"]
            assert app.workspace.actions.themes.runner.running is True
            assert (
                next(
                    choice for choice in theme_screen._choices if choice.value == "blossom"
                ).loading
                is True
            )
        finally:
            release.set()

        await _wait_until(
            lambda: not app.workspace.actions.themes.runner.running,
            pilot,
            description="theme history render",
        )
        assert not any(choice.loading for choice in theme_screen._choices)


@pytest.mark.asyncio
async def test_theme_persistence_failure_keeps_current_theme_and_clears_loading(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32), notifications=True) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "Theme", title="THEME")
        theme_screen = current_menu(app)
        assert isinstance(theme_screen, ChoiceScreen)

        def fail_save(_preferences: TuiPreferences) -> None:
            raise PersistenceError("theme storage unavailable")

        monkeypatch.setattr(app.state.display.store, "save", fail_save)
        options = theme_screen.query_one(OptionList)
        options.highlighted = options.get_option_index("original")
        await pilot.press("down", "enter")
        await _wait_until(
            lambda: not app.workspace.actions.themes.runner.running,
            pilot,
            description="failed theme switch",
        )
        await pilot.pause()

        assert app.tui_theme == TUI_THEMES["original"]
        assert TuiPreferencesStore(tmp_path, themes=TUI_THEMES).load().theme == "original"
        assert not any(choice.loading for choice in theme_screen._choices)
        assert list(theme_screen.query_one("#textual-toastrack").query("Toast"))


@pytest.mark.asyncio
async def test_display_menu_toggles_thinking_in_place(
    window_client,
    tmp_path: Path,
) -> None:
    preferences = TuiPreferencesStore(tmp_path, themes=TUI_THEMES)
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32), notifications=True) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "Display", title="DISPLAY")
        menu = current_menu(app)
        assert isinstance(menu, ChoiceScreen)
        assert [(choice.label, choice.enabled_state) for choice in menu._choices] == [
            ("Thinking", False),
            ("Harness messages", False),
            ("Execution traces", False),
        ]
        for shown in (True, False):
            await choose_menu(pilot, "Thinking")

            def saved(expected: bool = shown) -> bool:
                return menu._choices[0].enabled_state is expected

            await _wait_until(
                saved,
                pilot,
                description="thinking display saved and state refreshed",
            )
            assert app.screen is menu
            assert menu.page_title == "DISPLAY"
            assert preferences.load().reasoning_expanded is shown
        assert not list(menu.query_one("#textual-toastrack").query("Toast"))
        await pilot.press("escape")
        assert menu.page_title == "ACTIONS"


@pytest.mark.asyncio
async def test_action_menu_toggles_input_draft_memory_and_clears_disabled_state(
    window_client,
    tmp_path: Path,
) -> None:
    preferences = TuiPreferencesStore(tmp_path, themes=TUI_THEMES)
    drafts = TuiInputDraftStore(tmp_path)
    drafts.save(TuiInputDrafts().remember(None, "remember this draft"))
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        composer = app.query_one(Composer)
        assert composer.text == "remember this draft"
        await app.workspace.models.set_approval_mode("afk")

        await pilot.press("home", "slash", *"approval", "ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        menu = current_menu(app)
        assert isinstance(menu, ChoiceScreen)

        def draft_enabled():
            return next(
                choice.enabled_state
                for choice in menu._choices
                if choice.label == "Remember drafts"
            )

        assert draft_enabled() is True
        await choose_menu(pilot, "Remember drafts")
        await _wait_until(
            lambda: drafts.load() == TuiInputDrafts() and draft_enabled() is False,
            pilot,
            description="disabled draft memory and refreshed state",
        )
        assert app.screen is menu
        assert menu.page_title == "ACTIONS"
        assert preferences.load().input_draft_memory_enabled is False
        assert composer.text == "/approvalremember this draft"

        await choose_menu(pilot, "Remember drafts")
        await _wait_until(
            lambda: (
                draft_enabled() is True
                and drafts.load().welcome_configuration == app.client.draft_configuration
            ),
            pilot,
            description="re-enabled draft memory",
        )
        assert preferences.load().input_draft_memory_enabled is True
        assert drafts.load().draft_for(None) == "remember this draft"
        assert menu.page_title == "ACTIONS"


@pytest.mark.asyncio
async def test_theme_preview_is_local_and_cleared_when_picker_is_cancelled(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    preferences = TuiPreferencesStore(tmp_path, themes=TUI_THEMES)
    preferences.save(TuiPreferences(theme="sienna"))
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "Theme", title="THEME")
        theme_screen = current_menu(app)
        assert isinstance(theme_screen, ChoiceScreen)
        theme_options = theme_screen.query_one(OptionList)
        theme_options.highlighted = theme_options.get_option_index("sienna")

        await pilot.press("down")
        await pilot.pause()

        assert app.tui_theme == TUI_THEMES["sienna"]

        theme_options = theme_screen.query_one(OptionList)
        initial_index = theme_options.highlighted
        assert initial_index is not None
        enabled_indices = [
            index for index, option in enumerate(theme_options.options) if not option.disabled
        ]
        clear_calls = 0
        update_calls = 0
        clear_options = theme_options.clear_options
        update_choices = theme_screen.update_choices

        def counted_clear_options():
            nonlocal clear_calls
            clear_calls += 1
            return clear_options()

        def counted_update_choices(*args, **kwargs):
            nonlocal update_calls
            update_calls += 1
            return update_choices(*args, **kwargs)

        monkeypatch.setattr(theme_options, "clear_options", counted_clear_options)
        monkeypatch.setattr(theme_screen, "update_choices", counted_update_choices)
        repeated_moves = len(enabled_indices) * 8 + 7
        for _ in range(repeated_moves):
            theme_screen.action_next_choice()
        await pilot.pause()

        expected_index = enabled_indices[
            (enabled_indices.index(initial_index) + repeated_moves) % len(enabled_indices)
        ]
        assert theme_options.highlighted == expected_index
        assert clear_calls == 0
        assert update_calls == 1
        assert app.tui_theme == TUI_THEMES["sienna"]

        for _ in range(repeated_moves):
            theme_screen.action_previous_choice()
        await pilot.pause()

        assert theme_options.highlighted == initial_index
        assert clear_calls == 0
        assert update_calls == 2
        assert app.tui_theme == TUI_THEMES["sienna"]

        await pilot.press("escape")
        await pilot.pause()

        assert app.tui_theme == TUI_THEMES["sienna"]
        next(choice for choice in current_menu(app)._choices if choice.label == "Theme")
        assert preferences.load() == TuiPreferences(
            theme="sienna",
            recent_actions=("__ouro_theme__",),
            recent_workspaces=(str(Path.cwd()),),
        )
