import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from rich.text import Text
from textual.pilot import Pilot
from textual.widgets import Input, OptionList, Static

from ouro.bootstrap import build_configuration
from ouro.mcp import MCPServerConfigUpdate
from ouro.tools import Tool, ToolDefinition, ToolResult
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.models import McpServerStatus, TuiMCPServerConfiguration
from ouro.tui.terminal.startup import startup_screen_class
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME
from ouro.tui.ui.editors import ConfirmationScreen, EditableChoiceScreen
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.workflows.agent_forms import MCPConfigurationScreen
from ouro.tui.workflows.agents_mcp import _mcp_management_choices
from ouro.tui.workflows.settings_forms import ToolConfigurationScreen
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.welcome.components import WelcomeSystem
from tests.tui.app.providers import LiveMcpFactory, LiveMcpSession
from tests.tui.helpers import (
    _wait_for_welcome_render,
    current_menu,
    release_on_exit,
    run_ready_app,
    visible_label,
    wait_for_menu_action,
)
from tests.tui.helpers import wait_for_screen as _wait_for_screen
from tests.tui.helpers import wait_for_worker_group as _wait_for_worker_group
from tests.tui.helpers import wait_until as _wait_until


@pytest.mark.asyncio
@pytest.mark.parametrize("configured_at_start", [True, False])
async def test_mcp_connection_progress_updates_without_page_refresh(
    tmp_path: Path, configured_at_start: bool, window_client, monkeypatch
) -> None:
    session = LiveMcpSession()
    factory = LiveMcpFactory(session)
    monkeypatch.setattr("ouro.mcp.manager._default_client_factory", lambda: factory)
    update = MCPServerConfigUpdate(
        name="Live MCP",
        command="unused-in-test",
        auto_start=True,
        auto_reconnect=False,
        health_check_interval_seconds=60,
    )
    if configured_at_start:
        server_id = build_configuration(tmp_path).mcp.save_mcp_server(None, update).server_id
    client = await window_client(tmp_path)
    observer = await window_client(tmp_path)
    app = OuroTuiApp(home=tmp_path, client=client)

    async def tool_names():
        catalog = await observer.request("GET", "/v1/capabilities")
        return {tool["name"] for tool in catalog["tools"]}

    async with (
        asyncio.TaskGroup() as operations,
        run_ready_app(app, size=(100, 32)) as pilot,
        release_on_exit(session.initialize_gate),
    ):
        if not configured_at_start:
            server_id = await observer.request(
                "POST", "/v1/mcp", update=update.model_dump(exclude_none=True)
            )
            operations.create_task(observer.request("POST", f"/v1/mcp/{server_id}/start"))
        welcome = await _wait_for_welcome_render(app, pilot, contains="connecting")
        assert not isinstance(app.screen, startup_screen_class())
        assert not session.initialize_gate.is_set()
        await pilot.press("h", "i")
        assert app.query_one(Composer).text == "hi"
        system = welcome.query_one(WelcomeSystem)
        starting_status = visible_label(system._mcp)
        assert "0/1 connected • 0 tool(s) • 1 connecting" in starting_status

        session.initialize_gate.set()
        await _wait_until(
            lambda: "1/1 connected • 1 tool(s)" in visible_label(system._mcp),
            pilot,
            description="MCP connection status",
        )
        connected_status = visible_label(system._mcp)
        assert system._spinner_timer is None
        assert "1/1 connected • 1 tool(s)" in connected_status
        assert f"{server_id}__search" in await tool_names()

        session.tools.append(LiveMcpSession._tool("fetch"))
        factory.tools_changed()
        await _wait_until(
            lambda: "1/1 connected • 2 tool(s)" in visible_label(system._mcp),
            pilot,
            description="MCP tool discovery",
        )
        assert "1/1 connected • 2 tool(s)" in visible_label(system._mcp)
        assert {f"{server_id}__fetch", f"{server_id}__search"}.issubset(await tool_names())

        factory.connection_lost("connection lost")
        await _wait_until(
            lambda: "0/1 connected • 0 tool(s) • 1 failed" in visible_label(system._mcp),
            pilot,
            description="failed MCP connection status",
        )
        assert "0/1 connected • 0 tool(s) • 1 failed" in visible_label(system._mcp)
        assert f"{server_id}__search" not in await tool_names()

    assert (await observer.request("GET", "/v1/mcp"))[0]["status"] == "failed"


async def _open_mcp_management(app: OuroTuiApp, pilot: Pilot, action: str) -> ChoiceScreen:
    await pilot.press("ctrl+p")
    await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
    app.screen.query_one("#choice-filter", Input).value = "Manage MCPs"
    await pilot.pause()
    await pilot.press("enter")
    await _wait_for_screen(app, ChoiceScreen, title="MCPs")
    await pilot.press("enter")
    await _wait_for_screen(app, ChoiceScreen, title="MCP • local")
    menu = current_menu(app)
    assert isinstance(menu, ChoiceScreen)
    options = menu.query_one(OptionList)
    options.highlighted = options.get_option_index(action)
    options.focus()
    return menu


@pytest.mark.asyncio
async def test_mcp_catalog_can_create_edit_and_delete_its_last_entry(
    window_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))
    notices: list[str] = []
    monkeypatch.setattr(app, "notify", lambda message, **_: notices.append(message))
    monkeypatch.setattr(
        app.workspace.actions.mcp, "_ui", replace(app.workspace.actions.mcp._ui, notify=app.notify)
    )
    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        menu = current_menu(app)
        assert [choice.label for choice in menu._choices if choice.group == "MCPs"] == [
            "Manage MCPs",
            "+ mcp",
        ]
        menu.query_one(Input).value = "Manage MCPs"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCPs")
        assert app.screen is menu
        assert [(choice.value, choice.label) for choice in menu._choices] == [("+", "+")]
        await pilot.press("enter")
        await _wait_for_screen(app, MCPConfigurationScreen, title="ADD MCP")
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="MCPs")
        await wait_for_menu_action(pilot, menu)
        assert app.screen is menu
        assert menu.query_one(Input).has_focus
        await pilot.press("enter")
        await _wait_for_screen(app, MCPConfigurationScreen, title="ADD MCP")
        editor = current_menu(app)
        for field, value in (
            ("mcp-name", "Local"),
            ("mcp-target", "python"),
        ):
            options = editor.query_one(OptionList)
            options.highlighted = options.get_option_index(field)
            options.focus()
            await pilot.press("enter", *value, "enter")
        options.highlighted = options.get_option_index("mcp-save")
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCPs")
        await wait_for_menu_action(pilot, menu)
        assert app.screen is menu
        server_id = build_configuration(tmp_path).mcp.mcp_server_by_name("Local").server_id
        assert [choice.value for choice in menu._choices] == [server_id, "+"]
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index(server_id)
        options.focus()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCP • Local")
        assert app.screen is menu
        await pilot.press("enter")
        await _wait_for_screen(app, MCPConfigurationScreen, title="EDIT MCP")
        editor = current_menu(app)
        options = editor.query_one(OptionList)
        assert all(choice.value != "mcp-server-id" for choice in editor._choices)
        options.highlighted = options.get_option_index("mcp-name")
        options.focus()
        await pilot.press("enter", "ctrl+u", *"Renamed", "enter")
        options.highlighted = options.get_option_index("mcp-save")
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCP • Renamed")
        await wait_for_menu_action(pilot, menu)
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="MCPs")
        await _wait_for_worker_group(app, pilot, group="choice-return")
        assert (
            next(choice for choice in menu._choices if choice.value == server_id).label == "Renamed"
        )
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCP • Renamed")
        delete = next(choice for choice in menu._choices if choice.value == "remove")
        assert delete.label == "Delete"
        assert delete.destructive
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index("remove")
        options.focus()
        await pilot.press("enter")
        await _wait_for_screen(app, ConfirmationScreen, title="CONFIRM DELETE MCP")
        confirmation = next(choice for choice in current_menu(app)._choices if choice.destructive)
        assert (
            "Remove Renamed from your MCP servers after the next restart?"
            in confirmation.description
        )
        assert server_id not in confirmation.description
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="MCP • Renamed")
        await wait_for_menu_action(pilot, menu)
        assert build_configuration(tmp_path).mcp.mcp_server(server_id).name == "Renamed"
        await pilot.press("enter")
        await _wait_for_screen(app, ConfirmationScreen, title="CONFIRM DELETE MCP")
        await pilot.press("down", "enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCPs")
        await wait_for_menu_action(pilot, menu)
        assert app.screen is menu
        assert [choice.value for choice in menu._choices] == ["+"]
        assert any("Removed Renamed from settings. Restart OURO" in notice for notice in notices)
        assert any(
            "Saved settings for Renamed. Tool permissions apply now." in notice
            for notice in notices
        )
        assert all(server_id not in notice for notice in notices)
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        assert menu.query_one(Input).value == "Manage MCPs"


@pytest.mark.asyncio
async def test_mcp_connect_runs_in_background_and_contains_failures(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = build_configuration(tmp_path).mcp.set_mcp_server_by_name(
        "local",
        MCPServerConfigUpdate(command="unused-in-test", auto_start=False),
    )
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))
    operation_started = asyncio.Event()
    release_operation = asyncio.Event()
    runtime_status = "configured"
    start_calls = 0

    def runtime_servers() -> tuple[McpServerStatus, ...]:
        return (
            McpServerStatus(
                server_id=saved.server_id,
                name="local",
                transport="stdio",
                status=runtime_status,
            ),
        )

    async def failing_start(_server_id: str, action: str) -> McpServerStatus:
        nonlocal runtime_status, start_calls
        start_calls += 1
        runtime_status = "starting"
        operation_started.set()
        await release_operation.wait()
        runtime_status = "failed"
        raise RuntimeError("controlled MCP connection failure")

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        monkeypatch.setattr(app.client.sessions, "mcp_servers", runtime_servers)
        monkeypatch.setattr(app.client.sessions, "mcp_control", failing_start)
        await _open_mcp_management(app, pilot, "start")
        menu = current_menu(app)
        options = menu.query_one(OptionList)
        options.focus()

        await pilot.press("enter")
        await asyncio.wait_for(operation_started.wait(), timeout=1)

        assert app.screen is menu
        assert next(choice for choice in menu._choices if choice.value == "start").loading
        menu.query_one("#choice-filter", Input).value = "Connect"
        await pilot.pause()
        assert menu.query_one("#choice-filter", Input).value == "Connect"

        release_operation.set()
        deadline = asyncio.get_running_loop().time() + 2
        while next(choice for choice in menu._choices if choice.value == "start").loading:
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError("MCP failure did not clear the menu loading state")
            await pilot.pause(0.05)

        failed = next(choice for choice in menu._choices if choice.value == "start")
        assert failed.disabled is False
        assert app.screen is menu

        runtime_status = "connected"
        await menu.refresh_choices()
        connected = next(choice for choice in menu._choices if choice.value == "start")
        assert connected.disabled is True
        options.highlighted = options.get_option_index("start")
        await pilot.press("enter")
        await pilot.pause()
        assert start_calls == 1


@pytest.mark.asyncio
async def test_mcp_disconnect_runs_in_background_and_refreshes_status(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = build_configuration(tmp_path).mcp.set_mcp_server_by_name(
        "local",
        MCPServerConfigUpdate(command="unused-in-test", auto_start=False),
    )
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))
    operation_started = asyncio.Event()
    release_operation = asyncio.Event()
    runtime_status = "connected"

    def runtime_servers() -> tuple[McpServerStatus, ...]:
        return (
            McpServerStatus(
                server_id=saved.server_id,
                name="local",
                transport="stdio",
                status=runtime_status,
            ),
        )

    async def controlled_stop(_server_id: str, action: str) -> McpServerStatus:
        nonlocal runtime_status
        runtime_status = "stopping"
        operation_started.set()
        await release_operation.wait()
        runtime_status = "stopped"
        return runtime_servers()[0]

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        monkeypatch.setattr(app.client.sessions, "mcp_servers", runtime_servers)
        monkeypatch.setattr(app.client.sessions, "mcp_control", controlled_stop)
        await _open_mcp_management(app, pilot, "stop")
        menu = current_menu(app)
        options = menu.query_one(OptionList)
        options.focus()

        await pilot.press("enter")
        await asyncio.wait_for(operation_started.wait(), timeout=1)
        assert next(choice for choice in menu._choices if choice.value == "stop").loading
        menu.query_one("#choice-filter", Input).value = "Disconnect"
        await pilot.pause()
        assert menu.query_one("#choice-filter", Input).value == "Disconnect"

        release_operation.set()
        deadline = asyncio.get_running_loop().time() + 2
        while next(choice for choice in menu._choices if choice.value == "stop").loading:
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError("MCP stop did not clear the menu loading state")
            await pilot.pause(0.05)

        stopped = next(choice for choice in menu._choices if choice.value == "stop")
        assert stopped.disabled is True
        assert app.screen is menu
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="MCPs")
        assert (
            next(choice for choice in menu._choices if choice.value == saved.server_id).trailing
            == "stopped"
        )


@pytest.mark.asyncio
async def test_mcp_disconnect_then_connect_survives_closed_action_menus(
    window_client,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = build_configuration(tmp_path).mcp.set_mcp_server_by_name(
        "local",
        MCPServerConfigUpdate(command="unused-in-test", auto_start=False),
    )
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))
    runtime_status = "connected"
    stop_started = asyncio.Event()
    stop_release = asyncio.Event()
    stop_finished = asyncio.Event()
    start_started = asyncio.Event()
    start_release = asyncio.Event()
    start_finished = asyncio.Event()

    def runtime_servers() -> tuple[McpServerStatus, ...]:
        return (
            McpServerStatus(
                server_id=saved.server_id,
                name="local",
                transport="stdio",
                status=runtime_status,
                tool_count=1 if runtime_status == "connected" else 0,
            ),
        )

    async def controlled_stop(_server_id: str, action: str) -> McpServerStatus:
        nonlocal runtime_status
        runtime_status = "stopping"
        stop_started.set()
        await stop_release.wait()
        runtime_status = "stopped"
        stop_finished.set()
        return runtime_servers()[0]

    async def controlled_start(_server_id: str, action: str) -> McpServerStatus:
        nonlocal runtime_status
        runtime_status = "starting"
        start_started.set()
        await start_release.wait()
        runtime_status = "connected"
        start_finished.set()
        return runtime_servers()[0]

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        monkeypatch.setattr(app.client.sessions, "mcp_servers", runtime_servers)

        async def control(server_id: str, action: str) -> McpServerStatus:
            return await {"start": controlled_start, "stop": controlled_stop}[action](
                server_id, action
            )

        monkeypatch.setattr(app.client.sessions, "mcp_control", control)

        await _open_mcp_management(app, pilot, "stop")
        disconnected_menu = app.screen
        await pilot.press("enter")
        await asyncio.wait_for(stop_started.wait(), timeout=1)
        await pilot.press("escape", "escape", "escape")
        await pilot.pause()
        assert disconnected_menu.is_attached is False

        stop_release.set()
        await asyncio.wait_for(stop_finished.wait(), timeout=1)
        await pilot.pause()
        assert app.is_running is True

        await _open_mcp_management(app, pilot, "start")
        connected_menu = app.screen
        await pilot.press("enter")
        await asyncio.wait_for(start_started.wait(), timeout=1)
        await pilot.press("escape", "escape", "escape")
        await pilot.pause()
        assert connected_menu.is_attached is False

        start_release.set()
        await asyncio.wait_for(start_finished.wait(), timeout=1)
        await pilot.pause()

        assert app.is_running is True
        assert not isinstance(app.screen, ChoiceScreen)
        assert app.state.status.system.mcp_connected_count == 1


@pytest.fixture
def tool_sources(monkeypatch):
    def execute(invocation, context):
        return ToolResult(tool_call_id=invocation.tool_call_id, tool_name=invocation.tool_name)

    tools = [
        Tool(
            ToolDefinition(
                name,
                name,
                source=source,
                owner_id=owner,
                permission_mode="auto" if controlled else "approval",
                permission_control="tool" if controlled else "host",
            ),
            execute,
        )
        for name, source, owner, controlled in (
            ("BuiltinTest", "builtin", None, False),
            ("McpTest", "mcp", None, False),
            ("BuiltinPluginTest", "builtin_plugin", "dev.ouro.builtin", False),
            ("UserPluginTest", "user_plugin", "dev.ouro.user", False),
            ("ContractControlledTest", "user_plugin", "dev.ouro.user", True),
        )
    ]
    monkeypatch.setattr("ouro.tools.builtin.builtin_tools", lambda: tools)


@pytest.mark.asyncio
async def test_tool_permissions_group_all_registered_sources(
    tmp_path: Path, window_client, tool_sources
) -> None:
    build_configuration(tmp_path).execution.set_tool_permission("UnavailableTest", "deny")
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await pilot.pause()
        app.screen.query_one("#choice-filter", Input).value = "Tool"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="TOOL")

        groups = list(dict.fromkeys(choice.group for choice in current_menu(app)._choices))
        assert groups == ["EXECUTION", "PERMISSIONS", "ACTIONS"]
        headers = [c for c in current_menu(app)._choices if c.value.startswith("tool-source:")]
        assert [c.label for c in headers] == ["\nBuilt-in", "\nMCP", "\nPlugin"]
        assert all(c.disabled for c in headers)
        choices = {
            choice.value.removeprefix("permission:"): choice
            for choice in current_menu(app)._choices
            if choice.value.startswith("permission:")
        }
        assert choices["BuiltinTest"].label == "BuiltinTest"
        assert choices["McpTest"].label == "McpTest"
        assert choices["BuiltinPluginTest"].label == "dev.ouro.builtin: BuiltinPluginTest"
        assert choices["UserPluginTest"].label == "dev.ouro.user: UserPluginTest"
        assert choices["UnavailableTest"].label == "Unavailable: UnavailableTest"
        assert choices["BuiltinTest"].trailing == "approval"
        assert choices["ContractControlledTest"].trailing == "auto"
        assert choices["ContractControlledTest"].disabled is True
        assert choices["UserPluginTest"].disabled is False
        assert choices["UnavailableTest"].trailing == "unavailable"
        assert all(choice.description == "" for choice in choices.values())
        assert all(choice.group_trailing == "" for choice in choices.values())
        search = app.screen.query_one("#choice-filter", Input)
        search.value = "BuiltinTest"
        await pilot.pause()
        options = app.screen.query_one(OptionList)
        assert options.get_option("tool-source:Built-in").disabled
        assert options.option_count == 3
        assert options.highlighted == options.get_option_index("permission:BuiltinTest")
        search.value = "Plugin"
        await pilot.pause()
        assert options.get_option("tool-source:Plugin").disabled
        assert options.get_option("permission:BuiltinPluginTest")
        search.value = "no-matching-tool"
        await pilot.pause()
        assert options.option_count == 0


@pytest.mark.asyncio
async def test_tool_permission_selection_returns_to_refreshed_tool_menu(
    tmp_path: Path, window_client, tool_sources
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34), notifications=True) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await pilot.pause()
        app.screen.query_one("#choice-filter", Input).value = "Tool"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="TOOL")

        menu = current_menu(app)
        assert isinstance(menu, ToolConfigurationScreen)
        tool_screen: ToolConfigurationScreen = menu
        tool_screen.refresh_fields("tool-execution-mode")
        await pilot.press("enter")
        execution_mode = tool_screen.values["tool-execution-mode"]
        tool_screen.query_one("#choice-filter", Input).value = "BuiltinTest"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(
            app,
            ChoiceScreen,
            title="TOOL APPROVAL • BuiltinTest",
        )
        assert app.screen is not tool_screen
        assert sum(isinstance(screen, ChoiceScreen) for screen in app.screen_stack) == 3
        current = next(choice for choice in current_menu(app)._choices if choice.value == "default")
        assert [choice.label for choice in current_menu(app)._choices] == [
            "inherit",
            "auto",
            "approval",
            "deny",
        ]
        assert current.label == "inherit"
        assert current.marker == DEFAULT_TUI_THEME.selected_choice_marker
        assert current.trailing == "approval"
        assert all(choice.trailing != "current" for choice in current_menu(app)._choices)
        assert not app.screen.query_one("#choice-filter", Input).display
        options = app.screen.query_one(OptionList)
        options.highlighted = options.get_option_index("auto")
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="TOOL")

        assert app.screen is tool_screen
        assert tool_screen.values["tool-execution-mode"] == execution_mode
        assert visible_label(app.screen.query_one("#choice-title", Static)) == "TOOL"
        assert (
            next(
                choice
                for choice in current_menu(app)._choices
                if choice.value == "permission:BuiltinTest"
            ).trailing
            == "auto"
        )
        assert not list(app.screen.query("Toast"))
        assert (
            build_configuration(tmp_path).execution.permission_config().tools["BuiltinTest"]
            == "auto"
        )

        await pilot.press("enter")
        await _wait_for_screen(
            app,
            ChoiceScreen,
            title="TOOL APPROVAL • BuiltinTest",
        )
        assert app.screen is not tool_screen
        assert sum(isinstance(screen, ChoiceScreen) for screen in app.screen_stack) == 3
        assert "default" in {choice.value for choice in current_menu(app)._choices}
        assert "inherit" not in {choice.value for choice in current_menu(app)._choices}
        assert not app.screen.query_one("#choice-filter", Input).display
        options = app.screen.query_one(OptionList)
        options.highlighted = options.get_option_index("default")
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="TOOL")
        assert app.screen is tool_screen
        assert tool_screen.values["tool-execution-mode"] == execution_mode
        assert (
            next(
                choice
                for choice in current_menu(app)._choices
                if choice.value == "permission:BuiltinTest"
            ).trailing
            == "approval"
        )
        assert not list(app.screen.query("Toast"))
        assert (
            "BuiltinTest" not in build_configuration(tmp_path).execution.permission_config().tools
        )

        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="TOOL APPROVAL • BuiltinTest")
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="TOOL")
        assert tool_screen.values["tool-execution-mode"] == execution_mode
        tool_screen.query_one("#choice-filter", Input).value = ""
        await pilot.pause()
        tool_screen.refresh_fields("tool-config-save")
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await _wait_until(
            lambda: (
                build_configuration(tmp_path).execution.tool_execution_config().mode
                == execution_mode
            ),
            pilot,
            description="combined tool settings saved",
        )


@pytest.mark.parametrize(
    ("enabled", "runtime_status", "selectable_runtime_actions"),
    (
        (False, "disabled", set()),
        (True, None, set()),
        (True, "configured", {"start"}),
        (True, "failed", {"start"}),
        (True, "stopped", {"start"}),
        (True, "starting", {"stop"}),
        (True, "reconnecting", {"stop"}),
        (True, "connected", {"refresh", "restart", "stop"}),
        (True, "stopping", set()),
    ),
)
def test_mcp_management_menu_keeps_stable_actions_and_disables_unavailable_ones(
    tmp_path: Path,
    *,
    enabled: bool,
    runtime_status: str | None,
    selectable_runtime_actions: set[str],
) -> None:
    saved = build_configuration(tmp_path).mcp.set_mcp_server_by_name(
        "local",
        MCPServerConfigUpdate(command="python", enabled=enabled, auto_start=False),
    )
    config = saved
    status = (
        McpServerStatus(
            server_id=saved.server_id,
            name="local",
            transport="stdio",
            status=runtime_status,
        )
        if runtime_status is not None
        else None
    )

    choices = _mcp_management_choices(config, status)

    assert [choice.value for choice in choices] == [
        "edit",
        "toggle",
        "check",
        "start",
        "refresh",
        "restart",
        "stop",
        "remove",
    ]
    assert {choice.value for choice in choices if not choice.disabled} == {
        "edit",
        "toggle",
        "check",
        "remove",
        *selectable_runtime_actions,
    }
    assert next(choice for choice in choices if choice.value == "toggle").label == (
        "Disable" if enabled else "Enable"
    )


@pytest.mark.asyncio
async def test_mcp_management_returns_to_catalog_after_deletion(
    window_client, tmp_path: Path
) -> None:
    configuration = build_configuration(tmp_path)
    for name in ("keep", "remove"):
        configuration.mcp.set_mcp_server_by_name(
            name,
            MCPServerConfigUpdate(command="python", auto_start=False),
        )
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        app.screen.query_one("#choice-filter", Input).value = "Manage MCPs"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCPs")
        app.screen.query_one("#choice-filter", Input).value = "remove"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCP • remove")

        options = app.screen.query_one(OptionList)
        options.highlighted = options.get_option_index("remove")
        options.focus()
        await pilot.press("enter")
        await _wait_for_screen(app, ConfirmationScreen, title="CONFIRM DELETE MCP")
        await pilot.press("down", "enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCPs")

        assert [choice.label for choice in current_menu(app)._choices] == ["keep", "+"]


@pytest.mark.asyncio
async def test_mcp_runtime_actions_refresh_availability_without_rebuilding_menu(
    tmp_path: Path,
    window_client,
    monkeypatch,
) -> None:
    configuration = build_configuration(tmp_path)
    saved = configuration.mcp.set_mcp_server_by_name(
        "local",
        MCPServerConfigUpdate(
            command="unused-in-test",
            auto_start=False,
            auto_reconnect=False,
            health_check_interval_seconds=60,
        ),
    )
    session = LiveMcpSession()
    factory = LiveMcpFactory(session)
    monkeypatch.setattr("ouro.mcp.manager._default_client_factory", lambda: factory)
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with (
        run_ready_app(app, size=(100, 34)) as pilot,
        release_on_exit(session.initialize_gate),
    ):
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        action_screen = current_menu(app)
        action_screen.query_one("#choice-filter", Input).value = "Manage MCPs"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCPs")
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCP • local")

        options = action_screen.query_one("#choice-list", OptionList)
        assert options.get_option("start").disabled is False
        options.highlighted = options.get_option_index("start")
        options.focus()
        await pilot.press("enter")

        assert action_screen is app.screen
        await _wait_until(
            lambda: (
                next(choice for choice in action_screen._choices if choice.value == "start").loading
            ),
            pilot,
            description="MCP connection held at initialization",
        )
        action_screen.query_one("#choice-filter", Input).value = "runtime"
        await pilot.pause()
        assert action_screen.query_one("#choice-filter", Input).value == "runtime"

        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="MCPs")
        assert (
            next(
                choice for choice in action_screen._choices if choice.value == saved.server_id
            ).loading
            is True
        )

        session.initialize_gate.set()
        await _wait_until(
            lambda: (
                not next(
                    choice for choice in action_screen._choices if choice.value == saved.server_id
                ).loading
            ),
            pilot,
            description="MCP start reflected in its parent menu",
        )
        assert (
            next(
                choice for choice in action_screen._choices if choice.value == saved.server_id
            ).trailing
            == "connected"
        )

        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCP • local")
        options = action_screen.query_one("#choice-list", OptionList)

        assert action_screen is app.screen
        assert options.get_option("start").disabled is True
        assert options.get_option("refresh").disabled is False
        assert options.get_option("restart").disabled is False
        assert options.get_option("stop").disabled is False

        options.highlighted = options.get_option_index("stop")
        await pilot.press("enter")
        await _wait_until(
            lambda: options.get_option("stop").disabled,
            pilot,
            description="MCP stop reflected in its menu",
        )

        assert [choice.value for choice in action_screen._choices] == [
            "edit",
            "toggle",
            "check",
            "start",
            "refresh",
            "restart",
            "stop",
            "remove",
        ]
        assert options.get_option("start").disabled is False
        assert options.get_option("refresh").disabled is True
        assert options.get_option("restart").disabled is True
        assert options.get_option("stop").disabled is True

        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="MCPs")
        assert (
            next(
                choice for choice in action_screen._choices if choice.value == saved.server_id
            ).trailing
            == "stopped"
        )
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        assert any(choice.value.endswith(":mcp.list") for choice in action_screen._choices)


@pytest.mark.asyncio
async def test_mcp_configuration_screen_validates_json_and_returns_typed_draft(
    window_client,
    tmp_path: Path,
) -> None:
    app = OuroTuiApp(client=await window_client(tmp_path))
    results: list[object] = []

    async with run_ready_app(app, size=(100, 40)) as pilot:
        await pilot.pause()
        screen = MCPConfigurationScreen()
        app.push_screen(screen, callback=results.append)
        await pilot.pause()
        assert isinstance(screen, EditableChoiceScreen)
        assert all(choice.label != "Server ID" for choice in screen._choices)
        assert {choice.group for choice in screen._choices} == {
            "DETAILS",
            "CONNECTION",
            "PROCESS",
            "CREDENTIALS",
            "TOOLS",
            "CONNECTION SETTINGS",
            "ACTIONS",
        }
        target = next(choice for choice in screen._choices if choice.value == "mcp-target")
        assert target.label == "Command"
        assert target.edit_placeholder == (
            "Enter executable only (e.g. npx); put arguments in Arguments (JSON)"
        )
        screen.values["mcp-transport"] = "http"
        screen.refresh_fields("mcp-target")
        target = next(choice for choice in screen._choices if choice.value == "mcp-target")
        assert target.label == "URL"
        assert target.edit_placeholder == "Enter the MCP URL"
        screen.values["mcp-transport"] = "stdio"
        screen.refresh_fields("mcp-target")
        options = screen.query_one("#choice-list", OptionList)
        options.highlighted = options.get_option_index("mcp-name")
        options.focus()
        await pilot.press("enter")
        await pilot.pause()
        prompt = options.get_option("mcp-name").prompt
        assert isinstance(prompt, Text)
        assert "Enter a display name" in prompt.plain
        await pilot.press("escape")
        await pilot.pause()

        options.highlighted = options.get_option_index("mcp-name")
        options.focus()
        await pilot.press("enter", *"local")
        await pilot.pause()
        prompt = options.get_option("mcp-name").prompt
        assert isinstance(prompt, Text)
        assert "local" in prompt.plain
        await pilot.press("escape")
        await pilot.pause()

        screen.values.update(
            {
                "mcp-name": "Local server",
                "mcp-target": "python",
                "mcp-args": "not-json",
            }
        )
        screen.refresh_fields("mcp-save")
        save = next(choice for choice in screen._choices if choice.value == "mcp-save")
        assert save.disabled is True
        assert "valid JSON" in save.trailing

        screen.values["mcp-args"] = '["-m", "server"]'
        screen.values["mcp-tool-effects"] = '{"read":"read_only"}'
        screen.refresh_fields("mcp-save")
        await pilot.press("enter")
        await pilot.pause()

        assert len(results) == 1
        draft = results[0]
        assert isinstance(draft, TuiMCPServerConfiguration)
        assert draft.server_id is None
        assert draft.name == "Local server"
        assert draft.transport == "stdio"
        assert draft.target == "python"
        assert draft.args == ["-m", "server"]
        assert draft.tool_effect_overrides == {"read": "read_only"}
