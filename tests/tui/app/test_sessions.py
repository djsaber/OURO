from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from textual.containers import Vertical
from textual.widgets import Static

from ouro.config.reasoning import openai_chat_completions_effort_reasoning
from ouro.kernel.reasoning import ReasoningRequest
from ouro.tui.app import OuroTuiApp
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.widgets import ActivityIndicator
from ouro.tui.workspace.composer.catalog import command_named
from ouro.tui.workspace.composer.input import Composer
from tests.tui.helpers import current_menu, run_ready_app, seed_history, visible_label
from tests.tui.helpers import wait_for_screen as _wait_for_screen
from tests.tui.helpers import wait_for_worker_group as _wait_for_worker_group
from tests.tui.helpers import wait_until as _wait_until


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
        approval_cmd = command_named("/approval")
        assert approval_cmd is not None
        assert approval_cmd.title == "Tool approval"
        assert tuple(opt.value for opt in approval_cmd.argument_options) == (
            "ask",
            "review",
            "auto",
        )
        assert command_named("/unattended") is None
        assert command_named("/afk") is None
        indicator = app.query_one(ActivityIndicator)

        await pilot.press("slash", *"approval", "enter", *"review", "enter")
        await _wait_for_worker_group(app, pilot, group="composer-command")
        assert await app.client.session_approval_mode() == "review"
        assert await app.client.session_unattended() is False

        await pilot.press("slash", *"approval", "enter", "tab")
        await _wait_for_worker_group(app, pilot, group="composer-command")
        assert await app.client.session_approval_mode() == "review"
        assert await app.client.session_unattended() is True
        await _wait_until(
            lambda: "review/away" in visible_label(indicator),
            pilot,
            description="review unattended indicator",
        )

        await pilot.press("down", "enter")
        await _wait_for_worker_group(app, pilot, group="composer-command")
        assert await app.client.session_approval_mode() == "full_auto"
        assert await app.client.session_unattended() is True
        await _wait_until(
            lambda: "auto/away" in visible_label(indicator),
            pilot,
            description="full_auto unattended indicator",
        )

        await pilot.press("slash", *"approval away off", "enter")
        await _wait_for_worker_group(app, pilot, group="composer-command")
        assert await app.client.session_approval_mode() == "full_auto"
        assert await app.client.session_unattended() is False
        await _wait_until(
            lambda: (
                "auto" in visible_label(indicator) and "auto/away" not in visible_label(indicator)
            ),
            pilot,
            description="full_auto interactive indicator",
        )

        await pilot.press("slash", *"thinking", "enter", *"high", "enter")
        await _wait_for_worker_group(app, pilot, group="composer-command")
        state = await app.client.session_reasoning()
        assert state.requested.effort == "high"
        assert state.effective.effort == "high"


@pytest.mark.asyncio
async def test_invalid_approval_commands_warn_without_changing_or_submitting(
    window_client, tmp_path
):
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))
    async with run_ready_app(app, notifications=True) as pilot:
        for value in ("/approval invalid", "/approval afk", "/approval away never"):
            app.query_one(Composer).load_command(value)
            await pilot.pause()
            await pilot.press("enter")
            await _wait_for_worker_group(app, pilot, group="composer-command")
            assert any(
                "/approval" in n.message and n.severity == "warning" for n in app._notifications
            )
            assert await app.client.session_approval() == ("ask", False)
            assert app.client.selection.session_id is None


@pytest.mark.asyncio
async def test_queued_permissions_do_not_follow_session_switch(tmp_path, window_client):
    first = seed_history(tmp_path, "First", ())
    second = seed_history(tmp_path, "Second", ())
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path, configured=True))
    async with run_ready_app(app) as pilot:
        await app.workspace.sessions.open_session(first)
        await pilot.pause()
        async with app.workspace.win.state.interaction.submission_lock:
            await pilot.press("slash", *"approval auto/away", "enter")
            await pilot.pause()
            assert any(w.group == "composer-command" for w in app.workers)
            await app.workspace.sessions.open_session(second)
        await _wait_for_worker_group(app, pilot, group="composer-command")
        for sid in (first, second):
            view = await app.client.sessions.session_view(sid)
            assert (view.approval_mode, view.unattended) == ("ask", False)


@pytest.mark.asyncio
async def test_afk_updates_both_fields_together_and_indicator_reads_once(
    tmp_path, window_client, monkeypatch
):
    sid = seed_history(tmp_path, "Preset", ())
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path, configured=True))
    async with run_ready_app(app) as pilot:
        await app.workspace.sessions.open_session(sid)
        await pilot.pause()
        sessions = app.client.sessions
        save = AsyncMock(wraps=sessions.update_meta)
        monkeypatch.setattr(sessions, "update_meta", save)
        await app.workspace.commands.dispatch_command("/approval auto/away")
        save.assert_awaited_once_with(sid, approval_mode="full_auto", unattended=True)
        assert await app.client.session_approval() == ("full_auto", True)
        await pilot.pause()
        read = AsyncMock(wraps=sessions.session_view)
        monkeypatch.setattr(sessions, "session_view", read)
        await app.workspace.win.refresh_approval_indicator()
        read.assert_awaited_once_with(sid)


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

        for mode in ("review", "ask", "review"):
            await pilot.press("alt+a")
            await pilot.pause()
            assert await app.client.session_approval_mode() == mode
            assert await app.client.session_unattended() is False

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
        for key, title in (
            ("ctrl+o", "SESSION • USER"),
            ("ctrl+s", "SKILLS"),
            ("ctrl+s", "SKILLS"),
            ("ctrl+p", "ACTIONS"),
            ("ctrl+p", "ACTIONS"),
        ):
            await pilot.press(key)
            await _wait_for_screen(app, ChoiceScreen, title=title)

        await pilot.press("escape")
        assert not isinstance(app.screen, ChoiceScreen)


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

        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        assert app.screen is menu
        assert visible_label(menu.query_one("#choice-hint", Static)) == (ChoiceScreen.DEFAULT_HINT)

        await pilot.press("ctrl+n")
        await _wait_for_worker_group(app, pilot, group="navigation")
        assert not isinstance(app.screen, ChoiceScreen)
        assert app.state.session.title == "New conversation"
