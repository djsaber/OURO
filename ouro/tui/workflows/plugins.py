import asyncio
from contextlib import nullcontext
from functools import partial

from ouro.config.plugin_settings import InstalledPlugin
from ouro.kernel.permissions import ToolPolicyOverride
from ouro.tui.runtime.models import TuiPluginInstallConfiguration
from ouro.tui.terminal.presentation import PERMISSION_LABELS
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, TuiTheme
from ouro.tui.ui.editors import ConfirmationScreen
from ouro.tui.ui.form import FieldSpec, FormScreen, SaveAction
from ouro.tui.ui.menu import ChoiceScreen, open_navigation_menu
from ouro.tui.ui.menu_parts import Choice
from ouro.tui.workflows.context import WorkflowContext
from ouro.tui.workflows.settings_forms import TOOL_PERMISSION_CHOICES, tool_permission_choices


class PluginInstallScreen(FormScreen[TuiPluginInstallConfiguration]):
    def __init__(self, *, update: bool = False) -> None:
        self.action = "Update" if update else "Install"
        super().__init__(
            title=f"{self.action.upper()} PLUGIN",
            save=SaveAction("plugin-install", self.action),
            fields=(
                FieldSpec(
                    "plugin-source",
                    "Source",
                    "SOURCE",
                    empty="Required",
                    placeholder="Enter a local path, Git URL, or archive URL",
                ),
                FieldSpec(
                    "plugin-ref",
                    "Branch, tag or commit",
                    "SOURCE",
                    empty="Default",
                    placeholder="Optional branch, tag, or commit",
                ),
                FieldSpec(
                    "plugin-subdirectory",
                    "Subdirectory",
                    "SOURCE",
                    empty="Root",
                    placeholder="Optional package path inside the repository",
                ),
            ),
        )

    def draft(self) -> TuiPluginInstallConfiguration:
        source = self.values.get("plugin-source")
        if not source:
            raise ValueError("Source is required")
        return TuiPluginInstallConfiguration(
            source=source,
            ref=self.values.get("plugin-ref") or None,
            subdirectory=self.values.get("plugin-subdirectory") or None,
        )


_CONTRIBUTION_LABELS = {
    "tools": "tool",
    "commands": "command",
    "observers": "observer",
    "context_providers": "context",
    "system_prompt_providers": "system prompt",
    "compaction_strategies": "compaction",
    "skills": "skill",
    "mcp_servers": "mcp",
    "background_services": "service",
    "providers": "provider",
    "run_drivers": "driver",
    "continuation_policies": "continuation",
    "prompt_policies": "prompt",
    "turn_policies": "turn",
    "tool_policies": "tool policy",
    "approval_reviewers": "approval reviewer",
    "session_controllers": "host",
}


class PluginWorkflows:
    """Project application-owned plugin management into shared TUI menus."""

    def __init__(self, navigation: WorkflowContext) -> None:
        self._ui = navigation

    async def choose_plugins(
        self, *, menu: ChoiceScreen | None = None, switch: bool = False
    ) -> None:
        revision = menu.page_revision if menu is not None else None

        async def refresh_plugins() -> tuple[Choice, ...] | None:
            with self._ui.reporting("Could not load plugins"):
                with self._ui.loading(None):
                    plugins = await self._ui.client.sessions.plugins()
                return _plugin_choices(plugins)
            return None

        async def select_plugin(plugin_id: str) -> None:
            await self.manage_plugin(plugin_id, menu=plugin_menu)

        choices = await refresh_plugins()
        if not choices:
            return
        if menu is not None and (not menu.is_attached or menu.page_revision != revision):
            return

        plugin_menu = open_navigation_menu(
            self._ui.show,
            menu,
            switch=switch,
            navigation_id="plugins",
            title="PLUGINS",
            placeholder="Filter plugins…",
            choices=choices,
            on_select=select_plugin,
            on_refresh=refresh_plugins,
        )

    async def manage_plugin(self, plugin_id: str, menu: ChoiceScreen) -> None:
        try:
            plugin, permissions = await asyncio.gather(
                self._ui.client.sessions.plugin(plugin_id),
                self._ui.client.config.permission_configuration(),
            )
        except Exception as exc:  # noqa: BLE001
            self._ui.notify_error(exc, title="Could not load plugins")
            return
        current_plugin = plugin

        async def select_action(selected: str) -> tuple[Choice, ...] | None:
            revision = menu.page_revision
            if selected == "tool_policy":
                theme = self._ui.theme()
                try:
                    current_permissions = await self._ui.client.config.permission_configuration()
                except Exception as exc:
                    self._ui.notify_error(exc, title="Could not load plugin tool policy")
                    return None
                if not menu.is_attached or menu.page_revision != revision:
                    return None
                current_policy = current_permissions.plugins.get(plugin_id) or "default"

                async def save_policy(value: str) -> bool:
                    with self._ui.reporting("Could not change plugin tool policy"):
                        await self._ui.client.config.set_plugin_permission(
                            plugin_id, TOOL_PERMISSION_CHOICES[value]
                        )
                        return True
                    return False

                menu.push_picker(
                    f"TOOL POLICY{theme.inline_separator}{current_plugin.display_name}",
                    tool_permission_choices(),
                    current=current_policy,
                    save=save_policy,
                )
                return None
            with self._ui.loading(selected) if selected in {"enable", "disable"} else nullcontext():
                if selected in {"enable", "disable"}:
                    await self._set_plugin_enabled(plugin_id, enabled=selected == "enable")
                elif selected == "restart":
                    await self._restart_plugin(plugin_id)
                elif selected == "configure":
                    await self._configure_plugin(plugin_id, menu=menu)
                elif selected == "update":
                    draft = await menu.open_child(PluginInstallScreen(update=True))
                    if draft is not None:
                        try:
                            await self._ui.client.sessions.install_plugin(draft, owner=plugin_id)
                        except Exception as exc:
                            self._ui.notify_error(exc, title="Could not update the plugin")
                            return None
                elif selected == "remove":
                    await self._remove_plugin(plugin_id, menu=menu)
                    return None
                choices = await refresh_plugin_actions()
                if choices is not None and menu.is_attached and menu.page_revision == revision:
                    menu.update_description(
                        _plugin_description(current_plugin, theme=self._ui.theme())
                    )
                return choices

        choices = _plugin_action_choices(
            plugin, tool_policy=permissions.plugins.get(plugin_id), theme=self._ui.theme()
        )

        async def refresh_plugin_actions() -> tuple[Choice, ...] | None:
            nonlocal current_plugin
            with self._ui.reporting("Could not load plugins"):
                refreshed, refreshed_permissions = await asyncio.gather(
                    self._ui.client.sessions.plugin(plugin_id),
                    self._ui.client.config.permission_configuration(),
                )
                current_plugin = refreshed
                return _plugin_action_choices(
                    refreshed,
                    tool_policy=refreshed_permissions.plugins.get(plugin_id),
                    theme=self._ui.theme(),
                )
            return None

        menu.push_page(
            title=self._ui.theme().inline_separator.join(("PLUGIN", plugin.display_name)),
            description=_plugin_description(plugin, theme=self._ui.theme()),
            placeholder=None,
            choices=choices,
            on_select=select_action,
            on_refresh=refresh_plugin_actions,
        )

    async def install_plugin(self, *, menu: ChoiceScreen) -> None:
        draft = await menu.open_child(PluginInstallScreen())
        if draft is None:
            return
        with self._ui.reporting("Could not install the plugin"):
            with self._ui.loading(None):
                result = await self._ui.client.sessions.install_plugin(draft)
            suffix = "installed" if result.changed else "already installed"
            self._ui.notify(
                self._ui.theme().inline_separator.join(
                    (f"Plugin {suffix}: {result.plugin_id}", result.status.replace("_", " "))
                ),
                markup=False,
            )

    async def _configure_plugin(self, plugin_id: str, *, menu: ChoiceScreen) -> None:
        from ouro.tui.workflows.plugin_schema import PluginConfigurationScreen

        try:
            with self._ui.loading("configure"):
                view = await self._ui.client.sessions.plugin_configuration(plugin_id)

            screen = PluginConfigurationScreen(
                view,
                preview=self._ui.client.sessions.preview_plugin_configuration,
                apply=self._ui.client.sessions.configure_plugin,
                reload=partial(self._ui.client.sessions.plugin_configuration, plugin_id),
                theme=self._ui.theme(),
            )
            result = await menu.open_child(screen)
        except Exception as exc:  # noqa: BLE001
            self._ui.notify_error(exc, title="Plugin settings")
            return
        if result is None:
            return
        outcome = {
            "unchanged": "Settings already up to date",
            "saved": "Settings saved",
            "published": "Settings applied",
        }[result.outcome]
        summary = f"{outcome} for {plugin_id}. Plugin status: {result.status.replace('_', ' ')}."
        if result.status in {"degraded", "failed"}:
            self._ui.notify(
                "\n".join((summary, str(result.status))),
                severity="error" if result.status == "failed" else "warning",
                markup=False,
            )
        else:
            self._ui.notify(summary, markup=False)

    async def _set_plugin_enabled(self, plugin_id: str, *, enabled: bool) -> bool:
        with self._ui.reporting("Could not change the plugin status"):
            await self._ui.client.sessions.plugin_operation(
                "enable" if enabled else "disable", plugin_id
            )
            return True
        return False

    async def _restart_plugin(self, plugin_id: str) -> None:
        with self._ui.reporting("Could not restart the plugin"):
            with self._ui.loading("restart"):
                await self._ui.client.sessions.plugin_operation("restart", plugin_id)

    async def _remove_plugin(self, plugin_id: str, *, menu: ChoiceScreen) -> None:
        revision = menu.page_revision
        plugin = await self._ui.client.sessions.plugin(plugin_id)
        if not menu.is_attached or menu.page_revision != revision:
            return
        if not await ConfirmationScreen.ask(
            menu,
            "DELETE PLUGIN",
            f"Remove {plugin.display_name}? Your plugin data will be kept.",
            confirm_label="Delete",
        ):
            return
        try:
            with self._ui.loading("remove"):
                await self._ui.client.sessions.plugin_operation("remove", plugin_id)
        except Exception as exc:  # noqa: BLE001
            self._ui.notify_error(exc, title="Could not delete the plugin")
            return
        with self._ui.loading(None):
            choices = _plugin_choices(await self._ui.client.sessions.plugins())
        if not menu.is_attached or menu.page_revision != revision:
            return
        if not menu.pop_page(choices=choices, initial_value=plugin_id):
            menu.dismiss(None)


def _plugin_choices(plugins: tuple[InstalledPlugin, ...]) -> tuple[Choice, ...]:
    return tuple(
        Choice(
            plugin.name,
            plugin.display_name,
            description=plugin.name,
            enabled_state=plugin.enabled,
            trailing_badge="" if plugin.enabled else "Disabled",
            group="Built-in" if plugin.builtin else "User",
            trailing=f"v{plugin.version}" if plugin.version else "",
        )
        for plugin in sorted(plugins, key=lambda item: (not item.builtin, item.name.casefold()))
    )


def _plugin_description(plugin: InstalledPlugin, *, theme: TuiTheme = DEFAULT_TUI_THEME) -> str:
    version = f"v{plugin.version}" if plugin.version else ""
    return "\n\n".join(filter(None, (plugin.description, ", ".join(plugin.authors), version)))


def _plugin_action_choices(
    plugin: InstalledPlugin,
    *,
    tool_policy: ToolPolicyOverride | None = None,
    theme: TuiTheme = DEFAULT_TUI_THEME,
) -> tuple[Choice, ...]:
    actions: list[Choice] = []
    if not plugin.builtin:
        if plugin.configuration_supported:
            actions.append(Choice("configure", "Settings", group="ACTIONS"))
        actions.append(Choice("update", "Update", group="ACTIONS"))
    actions.extend(
        (
            Choice(
                "disable" if plugin.enabled else "enable",
                "Disable" if plugin.enabled else "Enable",
                trailing="" if plugin.status == "disabled" else plugin.status,
                group="ACTIONS",
            ),
            Choice(
                "restart",
                "Restart",
                group="ACTIONS",
                disabled=plugin.status not in {"active", "degraded", "failed"},
            ),
        )
    )
    if not plugin.builtin or bool(plugin.contributions.get("tools")) or tool_policy is not None:
        actions.append(
            Choice(
                "tool_policy",
                "Tool policy",
                trailing=PERMISSION_LABELS[tool_policy or "default"],
                group="ACTIONS",
            )
        )
    if not plugin.builtin:
        actions.append(
            Choice("remove", "Delete", group="ACTIONS", accent=theme.danger, destructive=True)
        )
    contributions = tuple(
        Choice(
            f"contribution:{kind}:{name}",
            f"/{name}" if kind == "commands" else name,
            group="CONTRIBUTIONS",
            trailing=_CONTRIBUTION_LABELS.get(kind, kind.replace("_", " ")),
            disabled=True,
        )
        for kind, names in plugin.contributions.items()
        for name in names
    )
    return (*contributions, *actions)
