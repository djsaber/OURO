from dataclasses import replace
from pathlib import Path

import pytest
from rich.console import Console
from rich.text import Text
from textual.app import App
from textual.widgets import Input, OptionList, Static

from ouro.bootstrap import build_configuration
from ouro.kernel.errors import PersistenceError
from ouro.kernel.reasoning import ReasoningCapability, ReasoningRequest
from ouro.mcp import MCPServerConfigUpdate
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.models import TuiCompactionConfiguration, TuiToolExecutionConfiguration
from ouro.tui.runtime.preferences import TuiPreferencesStore
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TUI_THEMES
from ouro.tui.ui.editors import EditableChoiceScreen
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_list import is_group_header
from ouro.tui.ui.menu_parts import Choice, grouped_choice_options
from ouro.tui.workflows.agent_forms import MCPConfigurationScreen
from ouro.tui.workflows.settings_forms import (
    CompactionConfigurationScreen,
    ToolConfigurationScreen,
    ToolExecutionScreen,
)
from ouro.tui.workspace.composer.input import Composer
from tests.tui.helpers import choose_menu, current_menu, run_ready_app, wait_for_menu_action
from tests.tui.helpers import wait_for_screen as _wait_for_screen
from tests.tui.helpers import wait_until as _wait_until


def test_choice_screen_projects_group_headers_as_disabled_options() -> None:
    options = grouped_choice_options(
        (
            Choice("today-1", "First", group="Today"),
            Choice("today-2", "Second", group="Today"),
            Choice("yesterday", "Third", group="Yesterday"),
        ),
        group_accent="#ffffff",
    )

    assert [option.id for option in options] == [
        None,
        "today-1",
        "today-2",
        None,
        None,
        "yesterday",
    ]
    assert options[0].disabled is True
    assert _option_text(options[0].prompt) == "Today"
    assert options[3].disabled is True
    assert _option_text(options[3].prompt) == " "
    assert options[4].disabled is True
    assert _option_text(options[4].prompt) == "Yesterday"


def test_choice_screen_projects_group_status_on_the_group_header() -> None:
    options = grouped_choice_options(
        (
            Choice(
                "endpoint",
                "Endpoint",
                group="Disabled provider",
                group_trailing="unavailable",
                disabled=True,
            ),
        ),
        group_accent="#ffffff",
    )

    console = Console(width=40, record=True)
    console.print(options[0].prompt)
    rendered = console.export_text().splitlines()[0]
    assert rendered.startswith("Disabled provider")
    assert rendered.endswith("unavailable")
    assert is_group_header(options[0]) is True
    assert is_group_header(options[1]) is False


def test_group_shortcuts_are_disabled_for_ungrouped_choice_screens() -> None:
    screen = ChoiceScreen(
        title="MODELS",
        placeholder="Filter models…",
        choices=(Choice("model", "Model"),),
    )

    assert screen.check_action("previous_group", ()) is False
    assert screen.check_action("next_group", ()) is False


@pytest.mark.asyncio
async def test_editable_choice_filter_owns_text_input_outside_inline_edit() -> None:
    app: App[None] = App()

    async def save_value(_choice_id: str, _value: str) -> tuple[Choice, ...]:
        return ()

    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        screen = EditableChoiceScreen(
            title="EDITABLE ITEMS",
            placeholder="Filter items…",
            choices=(Choice("item", "Item", group="ITEMS"),),
            on_save=save_value,
        )
        app.push_screen(screen)
        await pilot.pause()

        filter_input = screen.query_one("#choice-filter", Input)
        assert filter_input.has_focus is True

        await pilot.press(*tuple("abcd"), "home", "delete", "end", "backspace")
        assert filter_input.value == "bc"

        await pilot.press("ctrl+u")
        assert filter_input.value == ""

        await pilot.press("enter")
        await pilot.pause()
        assert screen._editing_value == "item"

        await pilot.press("escape")
        await pilot.pause()
        assert screen._editing_value is None
        assert filter_input.has_focus is True

        await pilot.press(*tuple("Item"))
        assert filter_input.value == "Item"

        await pilot.press("escape")
        await pilot.pause()


def test_choice_focus_position_clamps_to_last_enabled_option() -> None:
    menu = ChoiceScreen(
        title="Items",
        placeholder=None,
        choices=(
            Choice("first", "First", group="Current"),
            Choice("disabled", "Disabled", group="Current", disabled=True),
            Choice("last", "Last", group="Archived"),
        ),
    )
    options = menu._list
    options.show_rows(menu._choices, "", DEFAULT_TUI_THEME, menu.progress, None, 99)
    highlighted = options.highlighted

    assert highlighted is not None
    assert options.get_option_at_index(highlighted).id == "last"


@pytest.mark.asyncio
async def test_grouped_choice_filter_hides_empty_groups_and_selects_first_choice() -> None:
    app: App[None] = App()
    results: list[str | None] = []

    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        app.push_screen(
            ChoiceScreen(
                title="SESSIONS",
                placeholder="Filter sessions…",
                choices=(
                    Choice("today", "Today session", group="Today"),
                    Choice("yesterday", "Yesterday session", group="Archive"),
                ),
            ),
            callback=results.append,
        )
        await pilot.pause()

        options = app.screen.query_one(OptionList)
        assert options.option_count == 5
        assert options.highlighted == 1
        await pilot.press("right")
        assert options.highlighted == 4
        await pilot.press("left")
        assert options.highlighted == 1
        await pilot.press("left")
        assert options.highlighted == 4
        await pilot.press("right")
        assert options.highlighted == 1
        await pilot.press("down")
        assert options.highlighted == 4
        await pilot.press("up")
        assert options.highlighted == 1

        app.screen.query_one("#choice-filter", Input).value = "Archive"
        await pilot.pause()

        assert options.option_count == 2
        assert _option_text(options.get_option_at_index(0).prompt) == "Archive"
        assert options.highlighted == 1

        await pilot.press("enter", "enter")
        await pilot.pause()
        assert results == ["yesterday"]


@pytest.mark.asyncio
async def test_group_shortcuts_select_first_enabled_choice_after_disabled_rows() -> None:
    app: App[None] = App()

    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        app.push_screen(
            ChoiceScreen(
                title="GROUPS",
                placeholder="Filter choices…",
                choices=(
                    Choice("locked", "Locked", group="First", disabled=True),
                    Choice("available", "Available", group="First"),
                    Choice("second", "Second", group="Second"),
                ),
            )
        )
        await pilot.pause()

        options = app.screen.query_one(OptionList)
        assert options.highlighted is not None
        assert options.get_option_at_index(options.highlighted).id == "available"
        await pilot.press("right")
        assert options.highlighted is not None
        assert options.get_option_at_index(options.highlighted).id == "second"
        await pilot.press("right")
        assert options.highlighted is not None
        assert options.get_option_at_index(options.highlighted).id == "available"


@pytest.mark.asyncio
async def test_refreshing_choice_screen_can_retain_focus_position_across_groups() -> None:
    app: App[None] = App()

    async def move_selected(_selected: str) -> tuple[Choice, ...]:
        return (
            Choice("first", "First", group="Current"),
            Choice("third", "Third", group="Current"),
            Choice("second", "Second", group="Archived"),
        )

    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        app.push_screen(
            ChoiceScreen(
                title="SESSIONS",
                placeholder="Filter sessions…",
                choices=(
                    Choice("first", "First", group="Current"),
                    Choice("second", "Second", group="Current"),
                    Choice("third", "Third", group="Archived"),
                ),
                initial_value="second",
                on_select=move_selected,
                retain_focus_position_on_select=True,
            )
        )
        await pilot.pause()

        await pilot.press("enter")
        await pilot.pause()

        options = app.screen.query_one(OptionList)
        assert options.highlighted is not None
        assert options.get_option_at_index(options.highlighted).id == "third"


@pytest.mark.asyncio
async def test_grouped_choice_refresh_keeps_selection_and_updates_header_status() -> None:
    app: App[None] = App()
    first = Choice("first", "First", group="Current", group_trailing="1 item")
    second = Choice("second", "Second", group="Archive")
    async with app.run_test(size=(80, 24)) as pilot:
        menu = ChoiceScreen(
            title="GROUPS",
            placeholder="Filter choices…",
            choices=(first, second),
            initial_value="second",
        )
        app.push_screen(menu)
        await pilot.pause()
        updated = replace(first, label="Renamed", marker="●")
        menu.update_choices((updated, second), preferred_value="second")
        await pilot.pause()
        options = menu.query_one(OptionList)
        assert "Renamed" in _option_text(options.get_option("first").prompt)
        assert options.highlighted is not None
        assert options.get_option_at_index(options.highlighted).id == "second"

        menu.update_choices(
            (replace(updated, group_trailing="Updated"), second),
            preferred_value="second",
        )
        await pilot.pause()
        options = menu.query_one(OptionList)
        header = options.get_option_at_index(0)
        rendered = "".join(segment.text for segment in Console(width=60).render(header.prompt))
        assert "Current" in rendered and "Updated" in rendered and "1 item" not in rendered
        assert options.highlighted is not None
        assert options.get_option_at_index(options.highlighted).id == "second"


@pytest.mark.asyncio
async def test_retained_focus_clears_when_refresh_filter_has_no_choices() -> None:
    app: App[None] = App()

    async def archive_selected(_selected: str) -> tuple[Choice, ...]:
        return (Choice("only", "Only", group="Archived"),)

    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        app.push_screen(
            ChoiceScreen(
                title="SESSIONS",
                placeholder="Filter sessions…",
                choices=(Choice("only", "Only", group="Current"),),
                on_select=archive_selected,
                retain_focus_position_on_select=True,
            )
        )
        await pilot.pause()

        app.screen.query_one(Input).value = "Current"
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()

        options = app.screen.query_one(OptionList)
        assert options.option_count == 0
        assert options.highlighted is None


@pytest.mark.asyncio
async def test_choice_page_refreshes_parent_before_in_place_back_navigation() -> None:
    app: App[None] = App()
    label = "Before"

    async def refresh_parent() -> tuple[Choice, ...]:
        return (Choice("item", label),)

    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        screen = ChoiceScreen(
            title="ITEMS",
            placeholder="Filter items…",
            choices=(Choice("item", label),),
            on_refresh=refresh_parent,
        )
        app.push_screen(screen)
        await pilot.pause()
        screen.push_page(
            title="ITEM",
            placeholder="Choose an action…",
            choices=(Choice("edit", "Edit"),),
        )
        label = "After"

        await pilot.press("escape")
        await pilot.pause()

        assert app.screen is screen
        assert screen._title == "ITEMS"
        assert screen._choices == (Choice("item", "After"),)


@pytest.mark.asyncio
async def test_startup_resume_failure_opens_choice_dialog_and_keeps_tui_running(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = await window_client(tmp_path)
    session = await client.request("POST", "/v1/sessions", title="Damaged startup session")
    sid = session["meta"]["session_id"]
    app = OuroTuiApp(client=client, resume_session_id=sid)

    async def fail_load(_session_id: str) -> None:
        raise PersistenceError("session payload is incompatible")

    monkeypatch.setattr(app.client, "observe_session", fail_load)
    async with run_ready_app(app, size=(100, 32)) as pilot:
        await pilot.pause()

        assert isinstance(app.screen, ChoiceScreen)
        assert app.screen._title == "COULD NOT OPEN CONVERSATION"
        error = current_menu(app)._choices[0].description
        assert sid in error
        assert "session payload is incompatible" in error

        await pilot.press("enter")
        await pilot.pause()
        assert not isinstance(app.screen, ChoiceScreen)
        assert app.query_one(Composer).disabled is False
        assert app.is_running is True


@pytest.mark.asyncio
async def test_actions_persists_three_distinct_recent_choices_across_restart(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        for label, screen_type, title in (
            ("Theme", ChoiceScreen, "THEME"),
            ("Context compaction", CompactionConfigurationScreen, "CONTEXT COMPACTION"),
            ("Add MCP server", MCPConfigurationScreen, "ADD MCP SERVER"),
        ):
            await pilot.press("ctrl+p")
            await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
            assert "Recent" not in {choice.group for choice in current_menu(app)._choices}
            await choose_menu(pilot, label, title=title)
            assert isinstance(app.screen, screen_type)
            await pilot.press("escape")
            await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
            await pilot.press("escape")
            await _wait_until(
                lambda: not isinstance(app.screen, ChoiceScreen),
                pilot,
                description="actions menu closed",
            )

        preferences = TuiPreferencesStore(tmp_path, themes=TUI_THEMES).load()
        assert len(preferences.recent_actions) == 3

        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        assert [choice.label for choice in current_menu(app)._choices[:3]] == [
            "Add MCP server",
            "Context compaction",
            "Theme",
        ]
        assert all(choice.group == "Recent" for choice in current_menu(app)._choices[:3])

    restarted = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))
    async with run_ready_app(restarted, size=(100, 34)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(restarted, ChoiceScreen, title="ACTIONS")
        assert [choice.label for choice in current_menu(restarted)._choices[:3]] == [
            "Add MCP server",
            "Context compaction",
            "Theme",
        ]
        assert all(choice.group == "Recent" for choice in current_menu(restarted)._choices[:3])


@pytest.mark.asyncio
async def test_plugin_actions_reuse_grouped_menu_and_refresh_lifecycle_status(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34), notifications=True) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        app.screen.query_one("#choice-filter", Input).value = "Manage plugins"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="PLUGINS")

        plugin_screen = current_menu(app)
        detail = await app.client.sessions.plugin("agent_context")
        agent_context = next(
            choice for choice in plugin_screen._choices if choice.value == "agent_context"
        )
        assert agent_context.label == "Agent Context"
        assert agent_context.description == "agent_context"
        assert agent_context.group == "Built-in"
        assert agent_context.trailing == f"v{detail.version}"

        plugin_screen.query_one("#choice-filter", Input).value = "Agent Context"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="PLUGIN • Agent Context")
        assert app.screen is plugin_screen
        assert not plugin_screen.query_one("#choice-filter", Input).display
        description = plugin_screen.query_one("#choice-description", Static)
        assert description.display
        assert detail.description in str(description.content)
        assert detail.authors == ("ouro",) and "ouro" in str(description.content)
        assert f"v{detail.version}" in str(description.content)
        contributions = {
            choice.label for choice in plugin_screen._choices if choice.group == "CONTRIBUTIONS"
        }
        assert "before_model_request" in contributions
        assert (
            next(choice for choice in plugin_screen._choices if choice.value == "restart").disabled
            is False
        )
        assert "Agent Context" in app.state.status.system.plugin_active_names

        await pilot.press("enter")
        await wait_for_menu_action(pilot, plugin_screen)
        assert app.screen is plugin_screen
        lifecycle = {choice.value: choice for choice in plugin_screen._choices}
        assert lifecycle["enable"].trailing == ""
        assert lifecycle["restart"].disabled is True
        await _wait_until(
            lambda: "Agent Context" not in app.state.status.system.plugin_active_names,
            pilot,
            description="disabled plugin removed from welcome status",
        )

        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="PLUGINS")
        assert not description.display
        refreshed = next(
            choice for choice in plugin_screen._choices if choice.value == "agent_context"
        )
        assert refreshed.trailing == f"v{detail.version}"
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="PLUGIN • Agent Context")
        options = plugin_screen.query_one("#choice-list", OptionList)
        await pilot.click(options, offset=(4, options.get_option_index("enable")))
        await wait_for_menu_action(pilot, plugin_screen)
        assert app.screen is plugin_screen
        lifecycle = {choice.value: choice for choice in plugin_screen._choices}
        assert lifecycle["disable"].trailing == "active"
        assert lifecycle["restart"].disabled is False
        assert options.get_option("restart").disabled is False
        await _wait_until(
            lambda: "Agent Context" in app.state.status.system.plugin_active_names,
            pilot,
            description="enabled plugin listed in welcome status",
        )

        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="PLUGINS")
        refreshed = next(
            choice for choice in plugin_screen._choices if choice.value == "agent_context"
        )
        assert refreshed.marker == ""
        assert refreshed.trailing == "v1.0.0"


@pytest.mark.asyncio
async def test_configuration_choice_submenus_reuse_action_menu_without_flash(
    window_client,
    tmp_path: Path,
) -> None:
    saved = build_configuration(tmp_path).mcp.set_mcp_server_by_name(
        "local",
        MCPServerConfigUpdate(command="python", auto_start=False),
    )
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        action_screen = current_menu(app)

        action_screen.query_one("#choice-filter", Input).value = "Manage MCPs"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCP SERVERS")
        assert app.screen is action_screen

        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCP • local")
        assert app.screen is action_screen
        assert [choice.value for choice in current_menu(app)._choices] == [
            "edit",
            "toggle",
            "check",
            "start",
            "refresh",
            "restart",
            "stop",
            "remove",
        ]
        toggle = next(choice for choice in current_menu(app)._choices if choice.value == "toggle")
        assert toggle.label == "Disable"

        options = app.screen.query_one("#choice-list", OptionList)
        options.highlighted = options.get_option_index("toggle")
        options.focus()
        await pilot.press("enter")
        await wait_for_menu_action(pilot, action_screen)
        assert build_configuration(tmp_path).mcp.mcp_server(saved.server_id).enabled is False
        assert (
            next(choice for choice in current_menu(app)._choices if choice.value == "toggle").label
            == "Enable"
        )
        start = next(choice for choice in current_menu(app)._choices if choice.value == "start")
        assert start.label == "Connect"
        assert start.disabled is True
        assert options.get_option("start").disabled is True
        assert all(
            next(choice for choice in current_menu(app)._choices if choice.value == action).disabled
            for action in ("refresh", "restart", "stop")
        )
        assert all(options.get_option(action).disabled for action in ("refresh", "restart", "stop"))

        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="MCP SERVERS")
        assert (
            next(
                choice for choice in current_menu(app)._choices if choice.value == saved.server_id
            ).enabled_state
            is False
        )
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCP • local")
        options = app.screen.query_one("#choice-list", OptionList)
        await pilot.click(options, offset=(4, 1))
        await wait_for_menu_action(pilot, action_screen)
        assert build_configuration(tmp_path).mcp.mcp_server(saved.server_id).enabled is True
        assert (
            next(choice for choice in current_menu(app)._choices if choice.value == "toggle").label
            == "Disable"
        )
        assert (
            next(
                choice for choice in current_menu(app)._choices if choice.value == "start"
            ).disabled
            is False
        )

        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="MCP SERVERS")
        assert app.screen is action_screen
        assert (
            next(
                choice for choice in current_menu(app)._choices if choice.value == saved.server_id
            ).trailing
            == "configured"
        )
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        assert app.screen is action_screen


@pytest.mark.asyncio
async def test_action_submenus_restore_filter_and_keyboard_input_on_return(
    window_client,
    tmp_path: Path,
) -> None:
    client = await window_client(tmp_path)
    await client.request(
        "POST", "/v1/sessions", session_id="ses_navigation", title="Navigation session"
    )
    app = OuroTuiApp(client=client, home=tmp_path)

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        for action_label, title in (
            ("Theme", "THEME"),
            ("Open session", "SESSION • USER"),
            ("Archive session", "ARCHIVE SESSIONS • USER"),
            ("Keyboard help", "KEYBOARD HELP"),
        ):
            await pilot.press("ctrl+p")
            await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
            action_screen = current_menu(app)
            action_screen.query_one("#choice-filter", Input).value = action_label
            await pilot.pause()
            await pilot.press("enter")
            await _wait_for_screen(app, ChoiceScreen, title=title)

            await pilot.press("escape")
            await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
            assert app.screen is action_screen
            filter_input = action_screen.query_one("#choice-filter", Input)
            assert filter_input.value == action_label
            assert filter_input.cursor_position == len(action_label)
            assert filter_input.selection.is_empty
            assert filter_input.has_focus
            await pilot.press("x")
            assert filter_input.value == action_label + "x"
            await pilot.press("escape")


@pytest.mark.asyncio
async def test_tool_execution_uses_shared_grouped_inline_menu(
    window_client, tmp_path: Path
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    results: list[object] = []

    async with run_ready_app(app, size=(80, 24)) as pilot:
        await pilot.pause()
        current = await app.client.config.tool_execution_configuration()

        async def open_section(key: str) -> None:
            pytest.fail(f"Unexpected submenu: {key}")

        screen = ToolConfigurationScreen(
            current, on_update=app.client.config.update_tool_execution, on_open=open_section
        )
        app.push_screen(screen, callback=results.append)
        await pilot.pause()

        assert isinstance(screen, EditableChoiceScreen)
        assert [choice.label for choice in screen._choices] == [
            "Run together",
            "Max at once",
            "Output limit",
            "Execution",
            "Approval",
            "Save",
        ]
        assert screen._list.filtered["tool-max-concurrency"].trailing == "4 tools"
        assert screen._list.filtered["tool-max-output"].trailing == "100,000 characters"

        options = screen.query_one("#choice-list", OptionList)
        await pilot.click(options, offset=(4, 2))
        await pilot.pause()
        assert screen._editing_value == "tool-max-concurrency"
        await pilot.press("enter")
        await pilot.pause()
        assert screen._editing_value is None
        assert not results

        screen.refresh_fields("tool-execution-mode")
        await pilot.press("enter")
        await pilot.pause()
        assert screen.toggles["tool-execution-mode"] == (current.mode == "sequential")

        screen.refresh_fields("tool-config-save")
        await pilot.press("enter")
        await pilot.pause()
        assert len(results) == 1
        assert isinstance(results[0], TuiToolExecutionConfiguration)
        assert results[0].mode is None
        assert (await app.client.config.tool_execution_configuration()).mode != current.mode
        assert results[0].max_concurrency == current.max_concurrency


@pytest.mark.asyncio
async def test_compaction_uses_shared_grouped_inline_menu_and_returns_typed_draft(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path, configured=True))
    results: list[object] = []

    async with run_ready_app(app, size=(100, 42)) as pilot:
        await pilot.pause()
        runtime_models = await app.client.config.models()
        unsupported_model = runtime_models[0]
        capable_model = unsupported_model.model_copy(
            update={
                "key": "faux/thinking",
                "provider_id": "faux",
                "endpoint_id": "thinking",
                "display_name": "Thinking model",
                "reasoning": ReasoningCapability(
                    activation="toggle",
                    supported_efforts=("low", "high"),
                    default=ReasoningRequest(mode="enabled", effort="low"),
                ),
            }
        )
        models = (unsupported_model, capable_model)
        screen = CompactionConfigurationScreen(
            await app.client.config.compaction_configuration(),
            models=models,
            on_auto=app.client.config.set_auto_compaction,
        )
        app.push_screen(screen, callback=results.append)
        await pilot.pause()
        assert isinstance(screen, EditableChoiceScreen)
        assert [choice.group for choice in screen._choices] == [
            "STRATEGY",
            "STRATEGY",
            "STRATEGY",
            "THRESHOLDS",
            "THRESHOLDS",
            "MODEL",
            "MODEL",
            "MODEL",
            "MODEL",
            "ACTIONS",
        ]

        choices = {choice.value: choice for choice in screen._choices}
        assert choices["compaction-strategy"].disabled is True
        assert choices["compaction-fallback"].disabled is True
        assert choices["compaction-temperature"].disabled is False
        assert choices["compaction-max-output"].disabled is False
        assert choices["compaction-max-output"].label == "Max output tokens"
        assert choices["compaction-max-output"].trailing == "Auto"
        assert choices["compaction-reasoning"].disabled is False

        screen.refresh_fields("compaction-max-output")
        await pilot.press("enter", "5", "1", "2", "enter")
        assert screen.draft().max_output_tokens == 512
        await pilot.press("enter", "ctrl+u", "enter")

        screen.refresh_fields("compaction-model")
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="COMPACTION MODEL")
        assert isinstance(app.screen, ChoiceScreen)
        assert app.screen is not screen
        model_choices = current_menu(app)._choices
        assert model_choices[0].group == "MODEL SOURCE"
        assert model_choices[1].group == "MODEL SOURCE"
        assert model_choices[1].disabled is True
        screen._system_default_model = capable_model
        assert screen._model_choices()[1].disabled is False
        assert {choice.group for choice in model_choices[2:]} == {
            "Local",
        }
        app.screen.query_one("#choice-filter", Input).value = "Thinking model"
        await pilot.pause()
        await pilot.press("enter")
        await wait_for_menu_action(pilot, screen)
        assert app.screen is screen
        assert screen.values["compaction-model"] == capable_model.key
        choices = {choice.value: choice for choice in screen._choices}
        assert choices["compaction-temperature"].disabled is False
        assert choices["compaction-max-output"].disabled is False
        assert choices["compaction-reasoning"].disabled is False

        screen.values["compaction-trigger"] = "0.4"
        screen.values["compaction-target"] = "0.5"
        screen.refresh_fields("compaction-save")
        save = next(choice for choice in screen._choices if choice.value == "compaction-save")
        assert save.disabled is True
        assert "lower than" in save.trailing

        screen.values["compaction-target"] = "0.2"
        screen.refresh_fields("compaction-save")
        await pilot.press("enter")
        await pilot.pause()
        assert len(results) == 1
        assert isinstance(results[0], TuiCompactionConfiguration)
        assert results[0].trigger_ratio == 0.4
        assert results[0].target_ratio == 0.2
        assert results[0].max_output_tokens is None
        assert results[0].model_key == capable_model.key


def _option_text(prompt: object) -> str:
    assert isinstance(prompt, Text)
    return prompt.plain


@pytest.mark.asyncio
async def test_ptc_menu_edits_stable_identity_and_restores_inheritance(window_client, tmp_path):
    pytest.importorskip("pydantic_monty")
    client = await window_client(tmp_path)
    app = OuroTuiApp(client=client, home=tmp_path)
    config = app.client.config
    async with run_ready_app(app, size=(90, 25)) as pilot:
        tools = await config.tool_configurations()

        for iteration in range(2):
            current = await config.tool_execution_configuration()
            screen = ToolExecutionScreen(
                current, tools=tools, on_update=config.update_tool_execution
            )
            app.push_screen(screen)
            await pilot.pause()
            description = str(screen.query_one("#choice-description", Static).content)
            assert "native" in description and "ptc" in description
            if not iteration:
                assert not any(row.group == "PTC ROUTING" for row in screen._choices)
                assert "←/→ group" not in str(screen.query_one("#choice-hint", Static).content)
                await pilot.press("enter")
                await wait_for_menu_action(pilot, screen)
            assert screen._list.filtered["ptc-enabled"].label == "Execution mode"
            assert screen._list.filtered["ptc-enabled"].trailing_badge == "ptc"
            assert _option_text(screen._list.get_option_at_index(1).prompt) == " "
            assert _option_text(screen._list.get_option_at_index(2).prompt) == "PTC ROUTING"
            assert "←/→ group" in str(screen.query_one("#choice-hint", Static).content)
            await pilot.press("right")
            assert screen._selected_value() == screen._choices[1].value
            await pilot.press("left")
            assert screen._selected_value() == "ptc-enabled"
            for identity, default, override in (
                ("ouro.host/tools/Read", "ptc", "native"),
                ("plan:ExitPlanMode", "native", "ptc"),
            ):
                key = f"ptc:{identity}"
                row = screen._list.filtered[key]
                assert row.trailing == (override if iteration else default)
                await choose_menu(pilot, "", identity=key, title=f"EXECUTION • {row.label}")
                picker = current_menu(app)
                assert not picker.query_one("#choice-filter", Input).display
                assert [c.label for c in picker._choices] == ["default", "ptc", "native"]
                assert picker._list.filtered["default"].trailing == default
                selected = override if iteration else "default"
                assert picker._selected_value() == selected
                assert (
                    picker._list.filtered[selected].marker
                    == DEFAULT_TUI_THEME.selected_choice_marker
                )
                await choose_menu(pilot, "default" if iteration else override, title="EXECUTION")
                await wait_for_menu_action(pilot, screen)
                assert screen._list.filtered[key].trailing == (default if iteration else override)
            await pilot.press("escape")
            await pilot.pause()
            saved = await config.tool_execution_configuration()
            assert saved.ptc.enabled
            assert saved.ptc.tools == (
                {} if iteration else {"ouro.host/tools/Read": False, "plan:ExitPlanMode": True}
            )
