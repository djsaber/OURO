from collections.abc import Callable
from functools import partial
from typing import cast

from ouro.config.agent_profiles import AgentDefinitionCatalogView, AgentDefinitionView
from ouro.config.views import MCPServerConfigView
from ouro.tui.runtime.decoders import mcp_options
from ouro.tui.runtime.models import (
    McpServerStatus,
    TuiAgentDefinitionConfiguration,
    TuiAgentRuntimeConfiguration,
    TuiMCPServerConfiguration,
)
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TuiTheme
from ouro.tui.ui.editors import ConfirmationScreen
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_parts import Choice, display_sort_key
from ouro.tui.workflows.context import WorkflowContext


class AgentWorkflows:
    def __init__(self, navigation: WorkflowContext) -> None:
        self._ui = navigation

    async def configure_agent_policy(self, *, menu: ChoiceScreen) -> None:
        from ouro.tui.workflows.agent_forms import AgentDispatchPolicyScreen

        config = self._ui.client.config
        with self._ui.reporting("Subagent settings"):
            screen = AgentDispatchPolicyScreen(
                await config.agent_runtime_configuration(),
                models=await config.models(),
                theme=self._ui.theme(),
            )
            draft = await menu.open_child(screen)
            if draft is not None:
                await config.update_agent_runtime(cast(TuiAgentRuntimeConfiguration, draft))

    async def choose_agent_definitions(self, *, menu: ChoiceScreen) -> None:
        catalog: AgentDefinitionCatalogView

        async def refresh_definitions() -> tuple[Choice, ...] | None:
            nonlocal catalog
            with self._ui.reporting("Could not load subagents"):
                catalog = await self._ui.client.config.agent_definition_catalog()
                return _agent_definition_choices(catalog.definitions, theme=self._ui.theme())
            return None

        async def select_action(
            definition: AgentDefinitionView, revision: int, action: str
        ) -> None:
            nonlocal catalog
            agent_id = definition.agent_id
            if action == "edit":
                saved = await self.configure_agent_definition(
                    agent_id, expected_revision=revision, menu=menu
                )
            elif action == "delete":
                saved = await self._delete_agent_definition(
                    agent_id, expected_revision=revision, menu=menu
                )
            else:
                saved = None
                with self._ui.reporting("Could not update the subagent"):
                    saved = await self._ui.client.config.set_agent_definition_enabled(
                        agent_id, enabled=not definition.enabled, expected_revision=revision
                    )
            if saved is not None:
                catalog = saved
                menu.pop_page(
                    choices=_agent_definition_choices(saved.definitions, theme=self._ui.theme()),
                    initial_value=agent_id,
                )

        async def select_definition(agent_id: str) -> None:
            definition = next(item for item in catalog.definitions if item.agent_id == agent_id)
            menu.push_page(
                title=f"SUBAGENT{self._ui.theme().inline_separator}{definition.name}",
                description=(
                    "Current dispatch policy does not allow this subagent. "
                    "Enabling it does not override policy; adjust framework configuration or CLI."
                    if not definition.allowed_by_policy
                    else ""
                ),
                placeholder=None,
                choices=(
                    Choice("edit", "Edit", disabled=not definition.editable),
                    Choice("toggle", "Disable" if definition.enabled else "Enable"),
                    Choice(
                        "delete",
                        "Delete",
                        disabled=not definition.editable,
                        accent=self._ui.theme().danger if definition.editable else None,
                        destructive=definition.editable,
                    ),
                ),
                on_select=partial(select_action, definition, catalog.revision),
            )

        choices = await refresh_definitions()
        if choices is None:
            return
        menu.push_page(
            title="SUBAGENTS",
            description=_agent_catalog_notice(catalog),
            placeholder="Filter subagents…",
            choices=choices,
            on_select=select_definition,
            on_refresh=refresh_definitions,
        )

    async def configure_agent_definition(
        self,
        agent_id: str | None = None,
        *,
        expected_revision: int | None = None,
        menu: ChoiceScreen,
    ) -> AgentDefinitionCatalogView | None:
        from ouro.tui.workflows.agent_forms import AgentDefinitionConfigurationScreen

        config = self._ui.client.config
        title = "Could not load subagent settings"
        try:
            if expected_revision is None:
                expected_revision = (await config.agent_definition_catalog()).revision
            existing = await config.agent_definition(agent_id) if agent_id is not None else None
            screen = AgentDefinitionConfigurationScreen(
                await config.agent_definition_tools(),
                await config.models(),
                existing,
                theme=self._ui.theme(),
                system_default_model=await config.configured_default_model(),
            )
            draft = await menu.open_child(screen)
            if draft is None:
                return None
            title = (
                "Could not save subagent settings" if agent_id else "Could not create the subagent"
            )
            return await config.save_agent_definition(
                agent_id,
                cast(TuiAgentDefinitionConfiguration, draft),
                expected_revision=expected_revision,
            )
        except Exception as exc:
            self._ui.notify_error(exc, title=title)
            return None

    async def _delete_agent_definition(
        self, agent_id: str, *, expected_revision: int, menu: ChoiceScreen
    ) -> AgentDefinitionCatalogView | None:
        if not await ConfirmationScreen.ask(
            menu,
            title="DELETE SUBAGENT",
            message=(
                f"Delete {agent_id}? Current tasks can finish. New tasks cannot use this subagent."
            ),
            confirm_label="Delete",
        ):
            return None
        with self._ui.reporting("Could not delete the subagent"):
            saved = await self._ui.client.config.delete_agent_definition(
                agent_id, expected_revision=expected_revision
            )
            return saved
        return None


def _agent_catalog_notice(catalog: AgentDefinitionCatalogView) -> str:
    return (
        "Restart OURO to apply the new subagent settings. Status shows the settings in use."
        if catalog.policy_restart_required
        else ""
    )


def _agent_definition_choices(
    definitions: tuple[AgentDefinitionView, ...], *, theme: TuiTheme = DEFAULT_TUI_THEME
) -> tuple[Choice, ...]:
    from ouro.tui.workflows.agent_forms import agent_definition_status

    return tuple(
        Choice(
            definition.agent_id,
            definition.name,
            group="BUILT-IN" if definition.source == "builtin" else "USER",
            trailing=agent_definition_status(definition, theme=theme),
            enabled_state=definition.enabled,
        )
        for definition in sorted_agent_definitions(definitions)
    )


def sorted_agent_definitions(
    definitions: tuple[AgentDefinitionView, ...],
) -> tuple[AgentDefinitionView, ...]:
    return tuple(
        sorted(
            definitions,
            key=lambda item: (item.source != "builtin", item.name.casefold(), item.agent_id),
        )
    )


class MCPWorkflows:
    def __init__(self, navigation: WorkflowContext, sync_mcp_status: Callable[[], None]) -> None:
        self._ui = navigation
        self._sync_mcp_status = sync_mcp_status

    async def choose_mcp(self, *, menu: ChoiceScreen) -> None:
        async def refresh_servers() -> tuple[Choice, ...] | None:
            with self._ui.reporting("Could not load MCP servers"):
                configs = await self._ui.client.config.mcp_configurations()
                self._sync_mcp_status()
                runtime = {item.server_id: item for item in self._ui.client.sessions.mcp_servers()}
                return _mcp_choices(configs, runtime, theme=self._ui.theme())
            return None

        choices = await refresh_servers()
        if choices is None:
            return

        async def select_server(server_id: str) -> tuple[Choice, ...] | None:
            if server_id == "+":
                await self.configure_mcp(menu=menu)
            else:
                await self._manage_mcp(server_id, menu=menu)
            return None

        menu.push_page(
            title="MCPs",
            placeholder="Filter MCPs…",
            choices=choices,
            on_select=select_server,
            on_refresh=refresh_servers,
        )

    async def _manage_mcp(self, server_id: str, *, menu: ChoiceScreen) -> None:
        config: MCPServerConfigView
        status: McpServerStatus | None
        loading_action: str | None = None

        async def refresh_mcp_actions() -> tuple[Choice, ...] | None:
            nonlocal config, status
            with self._ui.reporting("Could not load MCP servers"):
                config = await self._ui.client.config.mcp_configuration(server_id)
                self._sync_mcp_status()
                status = next(
                    (
                        item
                        for item in self._ui.client.sessions.mcp_servers()
                        if item.server_id == server_id
                    ),
                    None,
                )
                return _mcp_management_choices(
                    config, status, loading_action=loading_action, theme=self._ui.theme()
                )
            return None

        async def finish_runtime_action(action: str, page_revision: int) -> None:
            nonlocal config, status, loading_action
            try:
                await self._run_mcp_action(server_id, action)
            finally:
                loading_action = None
            try:
                configs = await self._ui.client.config.mcp_configurations()
                runtime = {item.server_id: item for item in self._ui.client.sessions.mcp_servers()}
                config = next(item for item in configs if item.server_id == server_id)
                status = runtime.get(server_id)
            except Exception as exc:  # noqa: BLE001
                self._ui.notify_error(exc, title="Could not load MCP servers")
                return
            if menu.update_choices(
                _mcp_management_choices(config, status, theme=self._ui.theme()),
                expected_revision=page_revision,
                preferred_value=action,
            ):
                menu.update_parent_choices(
                    _mcp_choices(configs, runtime, theme=self._ui.theme()), initial_value=server_id
                )
            else:
                await menu.refresh_choices()

        async def select_action(selected: str) -> tuple[Choice, ...] | None:
            nonlocal config, status, loading_action
            if selected == "edit":
                saved = await self.configure_mcp(config, menu=menu)
                if saved is not None:
                    config = saved
                    menu.update_choices(
                        _mcp_management_choices(config, status, theme=self._ui.theme()),
                        title=f"MCP{self._ui.theme().inline_separator}{config.name}",
                    )
            elif selected == "toggle":
                if not await self._set_mcp_enabled(server_id, enabled=not config.enabled):
                    return None
                configs = await self._ui.client.config.mcp_configurations()
                runtime = {item.server_id: item for item in self._ui.client.sessions.mcp_servers()}
                config = next(item for item in configs if item.server_id == server_id)
                status = runtime.get(server_id)
                menu.update_parent_choices(
                    _mcp_choices(configs, runtime, theme=self._ui.theme()), initial_value=server_id
                )
                return _mcp_management_choices(config, status, theme=self._ui.theme())
            elif selected == "check":
                await self._check_mcp(server_id)
            elif selected in {"start", "stop", "restart", "refresh"}:
                if loading_action is not None:
                    return _mcp_management_choices(
                        config, status, loading_action=loading_action, theme=self._ui.theme()
                    )
                loading_action = selected
                self._ui.start(
                    partial(finish_runtime_action, selected, menu.page_revision),
                    group=f"mcp-menu-{server_id}",
                )
                return _mcp_management_choices(
                    config, status, loading_action=loading_action, theme=self._ui.theme()
                )
            elif selected == "remove":
                if await self._remove_mcp(config, menu=menu):
                    await menu.pop_page_refreshed()
            return None

        actions = await refresh_mcp_actions()
        if actions is None:
            return
        menu.push_page(
            title=f"MCP{self._ui.theme().inline_separator}{config.name}",
            placeholder=None,
            choices=actions,
            on_select=select_action,
            on_refresh=refresh_mcp_actions,
        )

    async def configure_mcp(
        self, existing: MCPServerConfigView | None = None, *, menu: ChoiceScreen
    ) -> MCPServerConfigView | None:
        from ouro.tui.workflows.agent_forms import MCPConfigurationScreen

        screen = MCPConfigurationScreen(existing, theme=self._ui.theme())
        draft = await menu.open_child(screen)
        if draft is None:
            return None
        mcp_draft = cast(TuiMCPServerConfiguration, draft)
        with self._ui.reporting("Could not save MCP settings"):
            identity = await self._ui.client.sessions.save_mcp(
                mcp_draft.server_id, **mcp_options(mcp_draft)
            )
            saved = await self._ui.client.config.mcp_configuration(identity)
            self._sync_mcp_status()
            self._ui.notify(
                f"Saved settings for {saved.name}. Tool permissions apply now. "
                "Restart OURO to apply connection changes.",
                markup=False,
            )
            return saved
        return None

    async def _check_mcp(self, server_id: str) -> None:
        with self._ui.reporting("Could not check the MCP connection"):
            with self._ui.loading("check"):
                result = await self._ui.client.config.check_mcp_server(server_id)
            if result.ok:
                self._ui.notify(
                    f"Connected to {result.server.name}. Tools found: {len(result.tool_names)}.",
                    markup=False,
                )
            else:
                self._ui.notify_error(
                    f"Could not verify the connection to {result.server.name}: "
                    f"{result.error or result.status}"
                )

    async def _run_mcp_action(self, server_id: str, action: str) -> McpServerStatus | None:
        with self._ui.reporting("MCP server action failed"):
            status = await self._ui.client.sessions.mcp_control(server_id, action)
            self._sync_mcp_status()
            if status.status == "failed":
                self._ui.notify_error(f"MCP {status.name}: {status.error or status.status}")
            return status
        return None

    async def _remove_mcp(self, config: MCPServerConfigView, *, menu: ChoiceScreen) -> bool:
        if not await ConfirmationScreen.ask(
            menu,
            title="DELETE MCP",
            message=f"Remove {config.name} from your MCP servers after the next restart?",
            confirm_label="Delete",
        ):
            return False
        with self._ui.reporting("Could not remove the MCP server"):
            await self._ui.client.sessions.remove_mcp_configuration(config.server_id)
            self._sync_mcp_status()
            self._ui.notify(
                f"Removed {config.name} from settings. Restart OURO to apply the change.",
                markup=False,
            )
            return True
        return False

    async def _set_mcp_enabled(self, server_id: str, *, enabled: bool) -> bool:
        with self._ui.reporting("Could not change the MCP server status"):
            await self._ui.client.sessions.save_mcp(server_id, enabled=enabled)
            self._sync_mcp_status()
            return True
        return False


def _mcp_labels(status: McpServerStatus | None) -> str:
    if status is None:
        return "next restart"
    return "" if status.status == "disabled" else status.status


def _mcp_choices(
    configs: tuple[MCPServerConfigView, ...],
    runtime: dict[str, McpServerStatus],
    *,
    theme: TuiTheme = DEFAULT_TUI_THEME,
) -> tuple[Choice, ...]:
    choices = tuple(
        Choice(
            config.server_id,
            config.name,
            enabled_state=config.enabled,
            group=config.transport.upper(),
            trailing=_mcp_labels(runtime.get(config.server_id)),
            loading=_mcp_status_is_loading(runtime.get(config.server_id)),
        )
        for config in sorted(
            configs,
            key=lambda item: (item.transport, display_sort_key(item.name, fallback=item.server_id)),
        )
    )
    return (*choices, Choice("+", "+"))


def _mcp_management_choices(
    config: MCPServerConfigView,
    status: McpServerStatus | None,
    *,
    loading_action: str | None = None,
    theme: TuiTheme = DEFAULT_TUI_THEME,
) -> tuple[Choice, ...]:
    runtime_status = status.status if status is not None else None
    if loading_action is None:
        if runtime_status in {"starting", "reconnecting"}:
            loading_action = "start"
        elif runtime_status == "stopping":
            loading_action = "stop"
    runtime_available = config.enabled and status is not None
    can_start = runtime_available and runtime_status in {"configured", "failed", "stopped"}
    can_manage_connection = runtime_available and runtime_status == "connected"
    can_stop = runtime_available and runtime_status in {"starting", "connected", "reconnecting"}

    return (
        Choice("edit", "Edit"),
        Choice("toggle", "Disable" if config.enabled else "Enable"),
        Choice("check", "Check connection"),
        Choice("start", "Connect", disabled=not can_start, loading=loading_action == "start"),
        Choice(
            "refresh",
            "Refresh tools",
            disabled=not can_manage_connection,
            loading=loading_action == "refresh",
        ),
        Choice(
            "restart",
            "Reconnect",
            disabled=not can_manage_connection,
            loading=loading_action == "restart",
        ),
        Choice("stop", "Disconnect", disabled=not can_stop, loading=loading_action == "stop"),
        Choice("remove", "Delete", accent=theme.danger, destructive=True),
    )


def _mcp_status_is_loading(status: McpServerStatus | None) -> bool:
    return status is not None and status.status in {"starting", "reconnecting", "stopping"}
