from dataclasses import dataclass
from typing import cast

from ouro.config import QueuedInputConsumptionMode
from ouro.kernel.permissions import ToolPolicyOverride
from ouro.tui.runtime.models import (
    ToolApprovalCatalog,
    TuiToolConfiguration,
    TuiToolExecutionConfiguration,
)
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
    search_alias: str = ""


SYSTEM_SETTING_ACTIONS = (
    SystemSettingAction("tasks.list", "Manage tasks", "Tasks"),
    SystemSettingAction("tasks.refresh", "Refresh tasks", "Tasks"),
    SystemSettingAction("tasks.create", "+ task", "Tasks", "Create task"),
    SystemSettingAction("queued_inputs.delivery", "Queued messages", "Settings"),
    SystemSettingAction("compaction.policy", "Context compaction", "Settings"),
    SystemSettingAction("prompts.manage", "Prompts", "Settings"),
    SystemSettingAction("data.transfer", "Data transfer", "Settings"),
    SystemSettingAction("tools.configure", "Tool", "Settings"),
    SystemSettingAction("providers.list", "Manage providers", "Providers"),
    SystemSettingAction("providers.endpoints.list", "Manage endpoints", "Providers"),
    SystemSettingAction("providers.endpoints.use", "Set default endpoint", "Providers"),
    SystemSettingAction("providers.add", "+ provider", "Providers", "Add provider"),
    SystemSettingAction("providers.endpoints.add", "+ endpoint", "Providers", "Add endpoint"),
    SystemSettingAction("plugins.list", "Manage plugins", "Plugins"),
    SystemSettingAction("plugins.install", "+ plugin", "Plugins", "Install plugin"),
    SystemSettingAction("agents.policy", "Subagent permissions", "Subagents"),
    SystemSettingAction("agents.list", "Manage subagents", "Subagents"),
    SystemSettingAction("agents.create", "+ subagent", "Subagents", "Create subagent"),
    SystemSettingAction("mcp.list", "MCP servers", "MCP", "Manage MCPs"),
    SystemSettingAction("mcp.add", "+ server", "MCP", "Add server\nAdd MCP server\n+ mcp"),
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

        async def select_mode(value: str) -> bool:
            with self._ui.reporting("Queued message settings"):
                mode = cast(QueuedInputConsumptionMode, value)
                saved = await self._ui.client.config.update_queued_input_consumption(mode)
                self._ui.notify(
                    "Waiting messages will be processed "
                    f"{_QUEUED_INPUT_CONSUMPTION_LABELS[saved.consumption_mode].lower()}.",
                    markup=False,
                )
                return True
            return False

        menu.push_picker(
            "QUEUED MESSAGES",
            tuple(
                Choice(mode, label, trailing=_QUEUED_INPUT_CONSUMPTION_DETAILS[mode])
                for mode, label in _QUEUED_INPUT_CONSUMPTION_LABELS.items()
            ),
            current=config.consumption_mode,
            save=select_mode,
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
        from ouro.tui.workflows.settings_forms import ToolApprovalScreen

        config = self._ui.client.config
        sessions = self._ui.client.sessions

        async def load_catalog() -> ToolApprovalCatalog | None:
            with self._ui.reporting("Could not load tool approval settings"):
                return await self._ui.client.tool_approval_catalog()
            return None

        async def set_mcp_server_policy(server_id: str, policy: ToolPolicyOverride | None) -> None:
            await sessions.save_mcp(server_id, policy=policy)

        async def set_tool_policy(
            tool: TuiToolConfiguration, policy: ToolPolicyOverride | None
        ) -> None:
            if tool.mcp_server_id and tool.mcp_tool_name:
                await sessions.save_mcp(
                    tool.mcp_server_id,
                    tool_policy_changes={tool.mcp_tool_name: policy},
                )
                return
            await config.set_tool_permission(tool, policy)

        catalog = await load_catalog()
        if catalog is None:
            return
        screen = ToolApprovalScreen(
            catalog,
            on_reload=load_catalog,
            on_set_reviewer=lambda reviewer_id, timeout: config.set_approval_reviewer(
                reviewer_id, timeout_seconds=timeout
            ),
            on_set_plugin=config.set_plugin_permission,
            on_set_mcp_server=set_mcp_server_policy,
            on_set_tool=set_tool_policy,
            theme=self._ui.theme(),
        )
        await parent.open_child(screen)
