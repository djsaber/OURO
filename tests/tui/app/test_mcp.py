import asyncio
from pathlib import Path

import pytest
from rich.text import Text
from textual.pilot import Pilot
from textual.widgets import Input, OptionList

from ouro.bootstrap import build_configuration
from ouro.kernel.errors import ConfigError
from ouro.mcp import MCPServerConfigUpdate
from ouro.tools import Tool, ToolDefinition, ToolResult
from ouro.tui.app import OuroTuiApp
from ouro.tui.runtime.models import McpServerStatus, TuiMCPServerConfiguration
from ouro.tui.terminal.startup import startup_screen_class
from ouro.tui.ui.editors import ConfirmationScreen
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.workflows.agent_forms import MCPConfigurationScreen
from ouro.tui.workspace.composer.input import Composer
from tests.tui.app.providers import LiveMcpFactory, LiveMcpSession
from tests.tui.helpers import (
    _wait_for_welcome_render,
    choose_menu,
    current_menu,
    release_on_exit,
    run_ready_app,
    screen_text,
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
        await _wait_for_welcome_render(app, pilot, contains="connecting")
        assert not isinstance(app.screen, startup_screen_class())
        assert not session.initialize_gate.is_set()
        await pilot.press("h", "i")
        assert app.query_one(Composer).text == "hi"
        assert "0/1 connected • 0 tool(s) • 1 connecting" in screen_text(app)

        session.initialize_gate.set()
        await _wait_until(
            lambda: "1/1 connected • 1 tool(s)" in screen_text(app),
            pilot,
            description="MCP connection status",
        )
        assert f"{server_id}__search" in await tool_names()

        session.tools.append(LiveMcpSession._tool("fetch"))
        factory.tools_changed()
        await _wait_until(
            lambda: "1/1 connected • 2 tool(s)" in screen_text(app),
            pilot,
            description="MCP tool discovery",
        )
        assert {f"{server_id}__fetch", f"{server_id}__search"}.issubset(await tool_names())

        factory.connection_lost("connection lost")
        await _wait_until(
            lambda: "0/1 connected • 0 tool(s) • 1 failed" in screen_text(app),
            pilot,
            description="failed MCP connection status",
        )
        assert f"{server_id}__search" not in await tool_names()

    assert (await observer.request("GET", "/v1/mcp"))[0]["status"] == "failed"


async def _open_mcp_management(app: OuroTuiApp, pilot: Pilot, action: str) -> ChoiceScreen:
    await pilot.press("ctrl+p")
    await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
    app.screen.query_one("#choice-filter", Input).value = "Manage MCPs"
    await pilot.pause()
    await pilot.press("enter")
    await _wait_for_screen(app, ChoiceScreen, title="MCP SERVERS")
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
    window_client, tmp_path: Path
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))
    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        menu = current_menu(app)
        menu.query_one(Input).value = "Manage MCPs"
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCP SERVERS")
        assert app.screen is menu
        await pilot.press("enter")
        await _wait_for_screen(app, MCPConfigurationScreen, title="ADD MCP SERVER")
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="MCP SERVERS")
        await wait_for_menu_action(pilot, menu)
        assert app.screen is menu
        assert menu.query_one(Input).has_focus
        await pilot.press("enter")
        await _wait_for_screen(app, MCPConfigurationScreen, title="ADD MCP SERVER")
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
        await _wait_for_screen(app, ChoiceScreen, title="MCP SERVERS")
        await wait_for_menu_action(pilot, menu)
        assert app.screen is menu
        server_id = build_configuration(tmp_path).mcp.mcp_server_by_name("Local").server_id
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index(server_id)
        options.focus()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCP • Local")
        assert app.screen is menu
        await pilot.press("enter")
        await _wait_for_screen(app, MCPConfigurationScreen, title="EDIT MCP SERVER")
        editor = current_menu(app)
        options = editor.query_one(OptionList)
        options.highlighted = options.get_option_index("mcp-name")
        options.focus()
        await pilot.press("enter", "ctrl+u", *"Renamed", "enter")
        options.highlighted = options.get_option_index("mcp-save")
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCP • Renamed")
        await wait_for_menu_action(pilot, menu)
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="MCP SERVERS")
        await _wait_for_worker_group(app, pilot, group="choice-return")
        assert "Renamed" in screen_text(app)
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCP • Renamed")
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index("remove")
        options.focus()
        await pilot.press("enter")
        await _wait_for_screen(app, ConfirmationScreen, title="CONFIRM DELETE MCP SERVER")
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="MCP • Renamed")
        await wait_for_menu_action(pilot, menu)
        assert build_configuration(tmp_path).mcp.mcp_server(server_id).name == "Renamed"
        await pilot.press("enter")
        await _wait_for_screen(app, ConfirmationScreen, title="CONFIRM DELETE MCP SERVER")
        await pilot.press("down", "enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCP SERVERS")
        await wait_for_menu_action(pilot, menu)
        assert app.screen is menu
        with pytest.raises(ConfigError):
            build_configuration(tmp_path).mcp.mcp_server(server_id)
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
        menu.query_one("#choice-filter", Input).value = "Connect"
        await pilot.pause()
        assert menu.query_one("#choice-filter", Input).value == "Connect"

        release_operation.set()
        await wait_for_menu_action(pilot, menu)

        assert options.get_option("start").disabled is False
        assert app.screen is menu

        runtime_status = "connected"
        await menu.refresh_choices()
        assert options.get_option("start").disabled is True
        options.highlighted = options.get_option_index("start")
        await pilot.press("enter")
        await pilot.pause()
        assert start_calls == 1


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
                identity=identity,
                effect=effect,
            ),
            execute,
        )
        for name, source, owner, identity, effect in (
            ("BuiltinTest", "builtin", None, "ouro.host/tools/BuiltinTest", "state_changing"),
            ("McpTest", "mcp", None, "ouro.host/tools/McpTest", "unknown"),
            (
                "BuiltinPluginTest",
                "builtin_plugin",
                "dev.ouro.builtin",
                "dev.ouro.builtin:BuiltinPluginTest",
                "state_changing",
            ),
            (
                "UserPluginTest",
                "user_plugin",
                "dev.ouro.user",
                "dev.ouro.user:UserPluginTest",
                "state_changing",
            ),
            (
                "ControlPluginTest",
                "user_plugin",
                "dev.ouro.user",
                "dev.ouro.user:ControlPluginTest",
                "control",
            ),
        )
    ]
    monkeypatch.setattr("ouro.tools.builtin.builtin_tools", lambda: tools)


@pytest.mark.parametrize(
    "field,value", [("mcp-tool-policies", "ask"), ("mcp-tool-effects", "read_only")]
)
def test_mcp_form_rejects_blank_tool_names(field, value):
    screen = MCPConfigurationScreen()
    screen.values.update(
        {"mcp-name": "Docs", "mcp-target": "python", field: '{"  ":"' + value + '"}'}
    )
    with pytest.raises(ValueError, match="Tool names"):
        screen.draft()


@pytest.mark.asyncio
async def test_offline_tool_policies_keep_their_owner_and_saved_value(tmp_path, window_client):
    cfg = build_configuration(tmp_path)
    cfg.execution.set_tool_permission("offline:Save", "allow")
    cfg.execution.set_plugin_permission("offline", "deny")
    saved = cfg.mcp.set_mcp_server_by_name(
        "Docs",
        MCPServerConfigUpdate(
            command="python", enabled=False, policy="deny", tool_policy_overrides={"search": "ask"}
        ),
    )
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))
    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "Tool", title="TOOL")
        await choose_menu(pilot, "Approval", title="APPROVAL")
        menu = current_menu(app)
        mcp_key = f"{saved.server_id}__search"
        for name in ("offline:Save", mcp_key):
            options = menu.query_one(OptionList)
            options.highlighted = options.get_option_index(name)
            options.focus()
            await pilot.press("enter")
            if name == mcp_key:
                with pytest.raises(ConfigError, match="owning MCP server"):
                    await app.client.config.set_tool_permission(name, "allow")
                options = menu.query_one(OptionList)
                options.highlighted = options.get_option_index("default")
                await pilot.pause()
                await pilot.press("enter")
            else:
                await pilot.press("escape")
            await _wait_for_screen(app, ChoiceScreen, title="APPROVAL")
        assert cfg.mcp.mcp_server(saved.server_id).tool_policy_overrides == {}
        assert cfg.execution.permission_config().tools == {"offline:Save": "allow"}


@pytest.mark.asyncio
async def test_tool_approval_screen_configures_reviewer_timeout_and_plugin_defaults(
    tmp_path: Path, window_client, tool_sources, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34), notifications=True) as pilot:
        await pilot.pause()
        original_capabilities = app.client.sessions.capabilities

        async def capabilities_with_custom_reviewer():
            catalog = dict(await original_capabilities())
            catalog["approval_reviewers"] = ["builtin.rules", "custom.reviewer"]
            return catalog

        monkeypatch.setattr(app.client.config, "_capabilities", capabilities_with_custom_reviewer)

        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "Tool", title="TOOL")
        await choose_menu(pilot, "Approval", title="APPROVAL")
        menu = current_menu(app)

        # 1. Select custom approval reviewer.
        await choose_menu(pilot, "Approval reviewer", title="APPROVAL • REVIEWER")
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index("custom.reviewer")
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="APPROVAL")
        assert (
            build_configuration(tmp_path).execution.permission_config().reviewer_id
            == "custom.reviewer"
        )

        # 2. Inline-edit reviewer timeout with validation.
        menu.query_one("#choice-filter", Input).value = ""
        await pilot.pause()
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index("__ouro_reviewer_timeout__")
        options.focus()
        await pilot.press("enter", "ctrl+u", *"999", "enter")
        await _wait_until(
            lambda: bool(app.screen.query("#textual-toastrack Toast")),
            pilot,
            description="invalid reviewer timeout error toast",
        )
        assert (
            build_configuration(tmp_path).execution.permission_config().reviewer_timeout_seconds
            == 10.0
        )
        await pilot.press("ctrl+u", *"25", "enter")
        await _wait_until(
            lambda: (
                build_configuration(tmp_path).execution.permission_config().reviewer_timeout_seconds
                == 25.0
            ),
            pilot,
            description="saved reviewer timeout",
        )

        # 3. Configure plugin default policy and verify reset back to default.
        options.highlighted = options.get_option_index("__ouro_plugin_policy__:dev.ouro.user")
        options.focus()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="APPROVAL • dev.ouro.user")
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index("allow")
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="APPROVAL")
        assert (
            build_configuration(tmp_path).execution.permission_config().plugins["dev.ouro.user"]
            == "allow"
        )

        options.highlighted = options.get_option_index("__ouro_plugin_policy__:dev.ouro.user")
        options.focus()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="APPROVAL • dev.ouro.user")
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index("default")
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="APPROVAL")
        assert (
            "dev.ouro.user"
            not in build_configuration(tmp_path).execution.permission_config().plugins
        )


@pytest.mark.asyncio
async def test_tool_approval_screen_configures_mcp_servers_and_mcp_tools_in_place(
    tmp_path: Path, window_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = build_configuration(tmp_path).mcp.set_mcp_server_by_name(
        "Docs",
        MCPServerConfigUpdate(command="python", auto_start=False),
    )
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34)) as pilot:
        await pilot.pause()
        original_capabilities = app.client.sessions.capabilities
        mcp_tool_name = f"{saved.server_id}__search"

        async def capabilities_with_mcp_tool():
            catalog = dict(await original_capabilities())
            catalog["tools"] = [
                *catalog["tools"],
                {
                    "name": mcp_tool_name,
                    "display_name": "Docs: Search",
                    "source": "mcp",
                    "owner_id": None,
                    "identity": f"ouro.host/tools/{mcp_tool_name}",
                    # Untrusted read-only annotation projects as unknown execution_effect.
                    "effect": "read_only",
                    "execution_effect": "unknown",
                    "ptc_by_default": True,
                    "metadata": {
                        "mcp_server_id": saved.server_id,
                        "mcp_tool_name": "search",
                        "effect_source": "mcp_annotation",
                        "trust_annotations": False,
                    },
                },
            ]
            return catalog

        monkeypatch.setattr(app.client.config, "_capabilities", capabilities_with_mcp_tool)

        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        await choose_menu(pilot, "Tool", title="TOOL")
        await choose_menu(pilot, "Approval", title="APPROVAL")
        menu = current_menu(app)
        server_key = f"__ouro_mcp_policy__:{saved.server_id}"
        options = menu.query_one(OptionList)

        # Untrusted MCP read-only hint renders as unknown, not read-only.
        mcp_prompt = "".join(
            segment.text for segment in app.console.render(options.get_option(mcp_tool_name).prompt)
        )
        assert "unknown" in mcp_prompt
        assert options.get_option(mcp_tool_name).disabled is False

        # 1. Configure MCP server default policy in place.
        options.highlighted = options.get_option_index(server_key)
        options.focus()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="APPROVAL • Docs")
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index("allow")
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="APPROVAL")
        assert build_configuration(tmp_path).mcp.mcp_server(saved.server_id).policy == "allow"

        # 2. Save MCP tool-level override.
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index(mcp_tool_name)
        options.focus()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="APPROVAL • Docs: Search")
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index("deny")
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="APPROVAL")
        assert build_configuration(tmp_path).mcp.mcp_server(
            saved.server_id
        ).tool_policy_overrides == {"search": "deny"}

        # 3. Reset MCP tool and MCP server policies back to default.
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index(mcp_tool_name)
        options.focus()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="APPROVAL • Docs: Search")
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index("default")
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="APPROVAL")
        assert (
            build_configuration(tmp_path).mcp.mcp_server(saved.server_id).tool_policy_overrides
            == {}
        )

        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index(server_key)
        options.focus()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="APPROVAL • Docs")
        options = menu.query_one(OptionList)
        options.highlighted = options.get_option_index("default")
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="APPROVAL")
        assert build_configuration(tmp_path).mcp.mcp_server(saved.server_id).policy is None


@pytest.mark.asyncio
async def test_mcp_configuration_screen_saves_approval_policy_and_trust_settings(
    window_client, tmp_path: Path
) -> None:
    saved = build_configuration(tmp_path).mcp.set_mcp_server_by_name(
        "local",
        MCPServerConfigUpdate(command="python", auto_start=False),
    )
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 38)) as pilot:
        await pilot.pause()
        await _open_mcp_management(app, pilot, "edit")
        await pilot.press("enter")
        await _wait_for_screen(app, MCPConfigurationScreen, title="EDIT MCP SERVER")
        editor = current_menu(app)
        options = editor.query_one(OptionList)

        options.highlighted = options.get_option_index("mcp-policy")
        options.focus()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="TOOL APPROVAL")
        picker_options = app.screen.query_one(OptionList)
        picker_options.highlighted = picker_options.get_option_index("ask")
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, MCPConfigurationScreen, title="EDIT MCP SERVER")

        options = editor.query_one(OptionList)
        options.highlighted = options.get_option_index("mcp-trust-annotations")
        options.focus()
        await pilot.press("enter")

        for field, value in (
            ("mcp-tool-policies", '{"search":"allow"}'),
            ("mcp-tool-effects", '{"search":"read_only"}'),
        ):
            options.highlighted = options.get_option_index(field)
            options.focus()
            await pilot.press("enter", *value, "enter")

        options.highlighted = options.get_option_index("mcp-save")
        options.focus()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="MCP • local")

        reloaded = build_configuration(tmp_path).mcp.mcp_server(saved.server_id)
        assert reloaded.policy == "ask"
        assert reloaded.trust_annotations is True
        assert reloaded.tool_policy_overrides == {"search": "allow"}
        assert reloaded.tool_effect_overrides == {"search": "read_only"}


@pytest.mark.asyncio
async def test_tool_permission_selection_returns_to_refreshed_approval_menu(
    tmp_path: Path, window_client, tool_sources
) -> None:
    app = OuroTuiApp(home=tmp_path, client=await window_client(tmp_path))

    async with run_ready_app(app, size=(100, 34), notifications=True) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+p")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")
        actions = current_menu(app)
        await choose_menu(pilot, "Tool", title="TOOL")
        await choose_menu(pilot, "Approval", title="APPROVAL")
        menu = current_menu(app)
        await choose_menu(pilot, "BuiltinTest", title="APPROVAL • BuiltinTest")
        assert app.screen is menu
        assert not app.screen.query_one("#choice-filter", Input).display
        options = app.screen.query_one(OptionList)
        options.highlighted = options.get_option_index("allow")
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="APPROVAL")

        assert app.screen is menu
        assert menu.query_one("#choice-filter", Input).value == "BuiltinTest"
        assert not list(app.screen.query("Toast"))
        assert (
            build_configuration(tmp_path)
            .execution.permission_config()
            .tools["ouro.host/tools/BuiltinTest"]
            == "allow"
        )

        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="APPROVAL • BuiltinTest")
        assert app.screen is menu
        assert not app.screen.query_one("#choice-filter", Input).display
        options = app.screen.query_one(OptionList)
        options.highlighted = options.get_option_index("default")
        await pilot.pause()
        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="APPROVAL")
        assert app.screen is menu
        assert not list(app.screen.query("Toast"))
        assert (
            "ouro.host/tools/BuiltinTest"
            not in build_configuration(tmp_path).execution.permission_config().tools
        )

        await pilot.press("enter")
        await _wait_for_screen(app, ChoiceScreen, title="APPROVAL • BuiltinTest")
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="APPROVAL")
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="TOOL")
        await choose_menu(pilot, "Run together")
        await choose_menu(pilot, "Save", title="ACTIONS")
        await wait_for_menu_action(pilot, actions)
        assert build_configuration(tmp_path).execution.tool_execution_config().mode == "parallel"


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
        await _wait_for_screen(app, ChoiceScreen, title="MCP SERVERS")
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
        await _wait_for_screen(app, ChoiceScreen, title="MCP SERVERS")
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

        assert options.get_option("start").disabled is False
        assert options.get_option("refresh").disabled is True
        assert options.get_option("restart").disabled is True
        assert options.get_option("stop").disabled is True

        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="MCP SERVERS")
        assert "stopped" in screen_text(app)
        await pilot.press("escape")
        await _wait_for_screen(app, ChoiceScreen, title="ACTIONS")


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
        await choose_menu(pilot, "Connection type", title="CONNECTION TYPE")
        await choose_menu(pilot, "Remote (HTTP)")
        await wait_for_menu_action(pilot, screen)
        assert "URL" in screen_text(app)
        await choose_menu(pilot, "Connection type", title="CONNECTION TYPE")
        await choose_menu(pilot, "Local process")
        await wait_for_menu_action(pilot, screen)
        options = screen.query_one("#choice-list", OptionList)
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
        assert options.get_option("mcp-save").disabled is True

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
