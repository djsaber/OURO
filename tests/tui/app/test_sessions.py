from pathlib import Path

import pytest
from textual.containers import Vertical
from textual.widgets import Static

from ouro.config.reasoning import openai_chat_completions_effort_reasoning
from ouro.kernel.reasoning import ReasoningRequest
from ouro.tui.app import OuroTuiApp
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.workspace.composer.input import Composer
from tests.tui.helpers import current_menu, run_ready_app, seed_history, visible_label
from tests.tui.helpers import wait_for_screen as _wait_for_screen
from tests.tui.helpers import wait_for_worker_group as _wait_for_worker_group


@pytest.mark.asyncio
async def test_session_settings_can_be_completed_with_keyboard_only(
    window_client, tmp_path: Path
) -> None:
    reasoning = openai_chat_completions_effort_reasoning(
        activation="toggle",
        supported_efforts=("low", "high"),
        default=ReasoningRequest(mode="enabled", effort="low"),
    )
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True, reasoning=reasoning))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()
        await pilot.press("slash", *"approval", "enter", *"afk", "enter")
        await pilot.pause()
        assert await app.client.session_approval_preset() == "afk"

        await pilot.press("slash", *"thinking", "enter", *"high", "enter")
        await pilot.pause()
        state = await app.client.session_reasoning()
        assert state.requested.effort == "high"
        assert state.effective.effort == "high"


@pytest.mark.asyncio
async def test_session_setting_shortcuts_cycle_and_wrap_available_values(
    window_client,
    tmp_path: Path,
) -> None:
    reasoning = openai_chat_completions_effort_reasoning(
        activation="toggle",
        supported_efforts=("low", "high"),
        default=ReasoningRequest(mode="enabled", effort="low"),
    )
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True, reasoning=reasoning))

    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()

        for expected in (
            ReasoningRequest(mode="enabled", effort="high"),
            ReasoningRequest(mode="disabled"),
            ReasoningRequest(mode="enabled", effort="low"),
        ):
            await pilot.press("alt+t")
            await pilot.pause()
            assert (await app.client.session_reasoning()).requested == expected

        for preset in ("auto", "approval", "deny", "afk", "inherit"):
            await pilot.press("alt+a")
            await pilot.pause()
            assert await app.client.session_approval_preset() == preset

        assert app.query_one(Composer).text == ""


@pytest.mark.asyncio
async def test_actions_and_session_shortcuts_switch_on_the_active_menu_surface(
    window_client,
    tmp_path: Path,
) -> None:
    seed_history(tmp_path, "Shortcut session", ())
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path, configured=True))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        menu = current_menu(app)

        for key, title, page_depth in (
            ("ctrl+o", "SESSION • USER", 1),
            ("ctrl+s", "SKILLS", 1),
            ("ctrl+s", "SKILLS", 1),
            ("ctrl+p", "ACTIONS", 0),
            ("ctrl+p", "ACTIONS", 0),
        ):
            await pilot.press(key)
            await _wait_for_screen(app, ChoiceScreen, title=title)
            assert app.screen is menu
            assert len(menu._page_stack) == page_depth
            assert sum(isinstance(screen, ChoiceScreen) for screen in app.screen_stack) == 1

        await pilot.press("escape")


@pytest.mark.asyncio
async def test_action_menu_executes_new_session_and_help_shortcuts_in_context(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        menu = current_menu(app)

        await pilot.press("f1")
        await _wait_for_screen(app, ChoiceScreen, title="KEYBOARD HELP")
        assert app.screen is menu
        assert sum(isinstance(screen, ChoiceScreen) for screen in app.screen_stack) == 1
        assert menu.query_one("#choice-panel", Vertical).display is True
        assert visible_label(menu.query_one("#choice-hint", Static)) == (
            app.tui_theme.inline_separator.join(("↑/↓ move", "←/→ group", "Esc back"))
        )
        assert {choice.group for choice in menu._choices} == {
            "SHORTCUTS",
            "COMMANDS",
            "PLUGIN COMMANDS",
        }
        shortcuts = {
            choice.label: choice.trailing for choice in menu._choices if choice.group == "SHORTCUTS"
        }
        assert shortcuts["Alt+T"] == "cycle model thinking"
        assert shortcuts["Alt+A"] == "cycle tool approval"
        assert shortcuts["Tab"] == "focus / switch menu domain"
        assert shortcuts["Alt+← / Alt+→"] == "previous / next session node"
        assert shortcuts["Alt+↑ / Alt+↓"] == "previous / next user message or approval page"
        assert shortcuts["Ctrl+Enter"] == "new line"
        assert shortcuts["Ctrl+G"] == "guide current task"
        assert shortcuts["Ctrl+S"] == "skills"
        files = next(choice for choice in menu._choices if choice.value == "command:@file")
        assert (files.group, files.label, files.trailing) == (
            "COMMANDS",
            "@file",
            "Reference files",
        )
        assert files.description == (
            "Type to filter; Space selects; Enter opens folders or adds references; Esc closes."
        )
        plugin_commands = tuple(
            choice for choice in menu._choices if choice.group == "PLUGIN COMMANDS"
        )
        goal = next(choice for choice in plugin_commands if choice.label == "/goal")
        plan = next(choice for choice in plugin_commands if choice.label == "/plan")
        assert goal.trailing == "Manage the session goal"
        assert plan.trailing == "Manage plan mode"

        await pilot.press("f1")
        await pilot.pause()
        assert app.screen is menu
        assert menu.navigation_id == "help"
        assert len(menu._page_stack) == 1

        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        assert app.screen is menu
        assert visible_label(menu.query_one("#choice-hint", Static)) == (ChoiceScreen.DEFAULT_HINT)

        await pilot.press("ctrl+n")
        await _wait_for_worker_group(app, pilot, group="navigation")
        assert not isinstance(app.screen, ChoiceScreen)
        assert len(app.screen_stack) == 1
        assert app.state.session.title == "New conversation"
