from dataclasses import dataclass
from typing import cast

from ouro.config import QueuedInputConsumptionMode
from ouro.tui.runtime.models import TuiToolConfiguration, TuiToolExecutionConfiguration
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_parts import Choice
from ouro.tui.workflows.context import WorkflowContext
from ouro.tui.workflows.model_choices import model_selection_label


@dataclass(frozen=True)
class SystemSettingAction:
    """Action IDs identify both workflows and persisted recent choices."""

    action_id: str
    label: str
    group: str


SYSTEM_SETTING_ACTIONS = (
    SystemSettingAction("tasks.list", "Manage tasks", "Tasks"),
    SystemSettingAction("tasks.refresh", "Update status", "Tasks"),
    SystemSettingAction("tasks.create", "+ task", "Tasks"),
    SystemSettingAction("queued_inputs.delivery", "Queued messages", "Settings"),
    SystemSettingAction("compaction.policy", "Context compaction", "Settings"),
    SystemSettingAction("prompts.manage", "Prompts", "Settings"),
    SystemSettingAction("data.transfer", "Data", "Settings"),
    SystemSettingAction("tools.configure", "Tool", "Settings"),
    SystemSettingAction("providers.list", "Manage providers", "Providers"),
    SystemSettingAction("providers.endpoints.list", "Manage endpoints", "Providers"),
    SystemSettingAction("providers.endpoints.use", "Set default endpoint", "Providers"),
    SystemSettingAction("providers.add", "+ provider", "Providers"),
    SystemSettingAction("providers.endpoints.add", "+ endpoint", "Providers"),
    SystemSettingAction("plugins.list", "Manage plugins", "Plugins"),
    SystemSettingAction("plugins.install", "+ plugin", "Plugins"),
    SystemSettingAction("agents.policy", "Subagent permissions", "Subagents"),
    SystemSettingAction("agents.list", "Manage subagents", "Subagents"),
    SystemSettingAction("agents.create", "+ subagent", "Subagents"),
    SystemSettingAction("mcp.list", "Manage MCPs", "MCPs"),
    SystemSettingAction("mcp.add", "+ mcp", "MCPs"),
    SystemSettingAction("skills.sources", "Skill sources", "Skills"),
    SystemSettingAction("skills.list", "Manage skills", "Skills"),
)


_QUEUED_INPUT_CONSUMPTION_LABELS: dict[QueuedInputConsumptionMode, str] = {
    "one_by_one": "One at a time",
    "all_at_once": "All at once",
}


_QUEUED_INPUT_CONSUMPTION_DETAILS: dict[QueuedInputConsumptionMode, str] = {
    "one_by_one": "Process each message separately",
    "all_at_once": "Process waiting messages together",
}


class ConfigurationWorkflows:
    """Own the keyboard-first TUI workflows for durable configuration."""

    def __init__(self, navigation: WorkflowContext) -> None:
        self._ui = navigation

    async def configure_queued_inputs(self, *, menu: ChoiceScreen) -> None:
        try:
            config = await self._ui.client.config.queued_input_configuration()
        except Exception as exc:  # noqa: BLE001 - configuration errors are user-visible.
            self._ui.notify_error(exc, title="Queued message settings")
            return

        def choices(selected: QueuedInputConsumptionMode) -> tuple[Choice, ...]:
            return tuple(
                Choice(
                    mode,
                    label,
                    trailing=_QUEUED_INPUT_CONSUMPTION_DETAILS[mode],
                    marker=(self._ui.theme().selected_choice_marker if mode == selected else ""),
                )
                for mode, label in _QUEUED_INPUT_CONSUMPTION_LABELS.items()
            )

        async def select_mode(value: str) -> tuple[Choice, ...] | None:
            with self._ui.reporting("Queued message settings"):
                mode = cast(QueuedInputConsumptionMode, value)
                saved = await self._ui.client.config.update_queued_input_consumption(mode)
                self._ui.notify(
                    "Waiting messages will be processed "
                    f"{_QUEUED_INPUT_CONSUMPTION_LABELS[saved.consumption_mode].lower()}.",
                    markup=False,
                )
                return choices(saved.consumption_mode)
            return None

        menu.push_page(
            title="QUEUED MESSAGES",
            placeholder=None,
            choices=choices(config.consumption_mode),
            initial_value=config.consumption_mode,
            on_select=select_mode,
        )

    async def configure_compaction(self, *, menu: ChoiceScreen) -> None:
        from ouro.tui.workflows.settings_forms import CompactionConfigurationScreen

        config = self._ui.client.config
        with self._ui.reporting("Conversation compaction settings"):
            current = await config.compaction_configuration()
            models = await config.models()
            screen = CompactionConfigurationScreen(
                current,
                models=models,
                on_auto=config.set_auto_compaction,
                theme=self._ui.theme(),
                system_default_model=await config.configured_default_model(),
            )
            draft = await menu.open_child(screen)
            if draft is None:
                return
            saved = await config.save_compaction_configuration(draft)
            route = (
                f"{saved.model.provider_id}/{saved.model.endpoint_id}"
                if saved.model.has_dedicated_endpoint
                else None
            )
            label = (
                "default model"
                if saved.model.use_default_model
                else model_selection_label(route, models, theme=self._ui.theme())
                if route
                else "conversation model"
            )
            self._ui.notify(
                f"Compaction settings saved for the next request. Model: {label}.", markup=False
            )

    async def configure_tools(self, *, menu: ChoiceScreen) -> None:
        from ouro.tui.workflows.settings_forms import ToolConfigurationScreen, ToolExecutionScreen

        config = self._ui.client.config

        async def open_section(section: str) -> None:
            if section == "approval":
                await self._configure_tool_approval(screen)
                return
            with self._ui.reporting("Execution"):
                execution = ToolExecutionScreen(
                    await config.tool_execution_configuration(),
                    tools=await config.tool_configurations(),
                    on_update=config.update_tool_execution,
                )
                await screen.open_child(execution)

        with self._ui.reporting("Tool settings"):
            screen = ToolConfigurationScreen(
                await config.tool_execution_configuration(),
                on_update=config.update_tool_execution,
                on_open=open_section,
            )
            draft = await menu.open_child(screen)
            if draft is None:
                return
            await config.update_tool_execution(draft)
            self._ui.notify("Tool limits saved.")

    async def _configure_tool_approval(
        self, parent: ChoiceScreen[TuiToolExecutionConfiguration]
    ) -> None:
        from ouro.tui.workflows.settings_forms import (
            TOOL_PERMISSION_CHOICES,
            tool_approval_choices,
            tool_mode_choices,
        )

        config = self._ui.client.config
        tools: dict[str, TuiToolConfiguration]

        async def refresh() -> tuple[Choice, ...] | None:
            nonlocal tools
            with self._ui.reporting("Could not load tool approval settings"):
                current = await config.tool_configurations()
                tools = {tool.name: tool for tool in current}
                return tool_approval_choices(current)
            return None

        async def select_tool(name: str) -> None:
            tool = tools[name]
            theme = self._ui.theme()
            current = tool.permission_override or "default"

            async def save_permission(value: str) -> None:
                revision = menu.page_revision
                with self._ui.reporting("Could not change tool permission"):
                    await config.set_tool_permission(name, TOOL_PERMISSION_CHOICES[value])
                    if menu.page_revision == revision:
                        await menu.pop_page_refreshed()

            menu.push_page(
                title=f"APPROVAL{theme.inline_separator}{tool.display_name}",
                placeholder=None,
                choices=tool_mode_choices(
                    TOOL_PERMISSION_CHOICES,
                    current=current,
                    default=tool.inherited_permission or "",
                    theme=theme,
                ),
                initial_value=current,
                on_select=save_permission,
            )

        choices = await refresh()
        if choices is None:
            return
        menu = ChoiceScreen(
            title="APPROVAL",
            description='Sessions in "inherit" mode use these defaults. "deny" always applies.',
            placeholder="Filter tools…",
            interaction_hint=ChoiceScreen.BACK_HINT,
            choices=choices,
            on_select=select_tool,
            on_refresh=refresh,
        )
        await parent.open_child(menu)
