import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import replace
from functools import partial
from inspect import isawaitable
from typing import Protocol

from textual.worker import Worker

from ouro.kernel.errors import OuroError
from ouro.tui.ui.menu import ChoiceScreen, open_navigation_menu
from ouro.tui.ui.menu_parts import Choice, MenuDestination
from ouro.tui.workflows.agents_mcp import AgentWorkflows, MCPWorkflows
from ouro.tui.workflows.appearance import DisplayMenu, ThemeMenu
from ouro.tui.workflows.plugins import PluginWorkflows
from ouro.tui.workflows.prompts import PromptWorkflows
from ouro.tui.workflows.providers import ProviderWorkflows
from ouro.tui.workflows.sessions import SessionMenu
from ouro.tui.workflows.settings import ConfigurationWorkflows
from ouro.tui.workflows.skills import SkillWorkflows
from ouro.tui.workflows.tasks import TaskWorkflows
from ouro.tui.workflows.transfer import TransferWorkflows

_SESSION_GROUPING_ACTION = "__ouro_session_grouping__"
_THEME_ACTION = "__ouro_theme__"
_DISPLAY_ACTION = "__ouro_display__"
_INPUT_DRAFT_MEMORY_ACTION = "__ouro_input_draft_memory__"
_RENAME_SESSION_ACTION = "__ouro_rename_session__"
_ARCHIVE_SESSION_ACTION = "__ouro_archive_session__"
_DELETE_SESSION_ACTION = "__ouro_delete_session__"
_SYSTEM_SETTING_ACTION_PREFIX = "__ouro_system_setting__:"
_RECENT_ACTION_PREFIX = "__ouro_recent_action__:"
_MENU_ACTIONS: MenuDestination = "actions"
_MENU_PLUGINS: MenuDestination = "plugins"
_MENU_SESSIONS: MenuDestination = "sessions"
_MENU_TASKS: MenuDestination = "tasks"
_MENU_SKILLS: MenuDestination = "skills"
_MENU_HELP: MenuDestination = "help"
_ACTION_GROUP_RANK = {
    group: rank
    for rank, group in enumerate(
        (
            "Settings",
            "Sessions",
            "Tasks",
            "Providers",
            "Plugins",
            "Subagents",
            "MCP",
            "Skills",
            "Support",
        )
    )
}
_LOG = logging.getLogger(__name__)


class MenuHost(Protocol):
    @property
    def task_error(self) -> str | None: ...
    def active_navigation_menu(self) -> ChoiceScreen | None: ...
    def modal_open(self) -> bool: ...
    def shortcut(self, action: str) -> str: ...
    async def sync_task_status(self) -> None: ...
    def sync_mcp_status(self) -> None: ...


class MenuPage(Protocol):
    def __call__(self, *, menu: ChoiceScreen | None, switch: bool) -> Awaitable[None]: ...


class MenuHandler(Protocol):
    def __call__(self, *, menu: ChoiceScreen) -> object: ...


MenuAction = tuple[Choice, MenuHandler]


class CommandHelp(Protocol):
    def help_rows(self) -> tuple[Choice, ...]: ...
    def menu_commands(self) -> tuple[tuple[Choice, MenuDestination | None], ...]: ...


class ActionMenus:
    def __init__(
        self,
        session_menu: SessionMenu,
        themes: ThemeMenu,
        display_menu: DisplayMenu,
        host: MenuHost,
        commands: CommandHelp,
        *,
        end_navigation: Callable[[], None],
        dispatch: Callable[[str, str | None], Awaitable[None]],
        set_draft_memory: Callable[[str], Coroutine[None, None, bool]],
    ) -> None:
        self.session_menu = session_menu
        self.themes = themes
        self.display_menu = display_menu
        self.nav = nav = session_menu.nav
        self.display = session_menu.display
        self.host = host
        self.commands = commands
        self.end_navigation = end_navigation
        self.dispatch = dispatch
        self.set_draft_memory = set_draft_memory
        self.data_transfer = TransferWorkflows(
            config=nav.client.config,
            workspace=lambda: nav.client.selection.workspace,
            show=nav.show,
            notify=nav.notify,
            start=lambda work: nav.start(work, group="data-transfer-operation"),
        )
        self.providers = ProviderWorkflows(nav)
        self.tasks = TaskWorkflows(
            nav, open_session=session_menu.actions.open_session, sync_status=host.sync_task_status
        )
        self.mcp = MCPWorkflows(nav, host.sync_mcp_status)
        self.plugins = PluginWorkflows(nav)
        self.prompts = PromptWorkflows(nav)
        self.agents = AgentWorkflows(nav)
        self.configuration = ConfigurationWorkflows(nav)
        self.skills = SkillWorkflows(nav)

    async def refresh_tasks(self) -> None:
        await self.host.sync_task_status()
        self.nav.notify(
            self.host.task_error or "Task status updated",
            severity="error" if self.host.task_error else "information",
            markup=False,
        )

    def menu_actions(self) -> tuple[MenuAction, ...]:
        theme = self.nav.theme()
        preferences: tuple[MenuAction, ...] = (
            (
                Choice(
                    _THEME_ACTION,
                    "Theme",
                    accent=theme.accent,
                    trailing=theme.label,
                    trailing_swatch=theme.accent,
                    group="Settings",
                ),
                self.themes.choose_theme,
            ),
            (
                Choice(_DISPLAY_ACTION, "Display", group="Settings"),
                self.display_menu.choose_display,
            ),
            (
                Choice(_SESSION_GROUPING_ACTION, "Session grouping", group="Settings"),
                self.display_menu.choose_session_grouping,
            ),
        )
        if not self.session_menu.session.allows("manage"):
            return preferences

        def setting(
            key: str,
            label: str,
            group: str,
            run: MenuHandler,
            alias: str = "",
            shortcut: str = "",
        ) -> MenuAction:
            choice = Choice(
                _SYSTEM_SETTING_ACTION_PREFIX + key,
                label,
                group=group,
                search_alias=alias,
                trailing=self.host.shortcut(shortcut) if shortcut else "",
            )
            return choice, run

        return (
            *preferences,
            (
                Choice(_RENAME_SESSION_ACTION, "Rename session", group="Sessions"),
                lambda menu: self.session_menu.choose_session(menu=menu, operation="rename"),
            ),
            (
                Choice(_ARCHIVE_SESSION_ACTION, "Archive session", group="Sessions"),
                lambda menu: self.session_menu.choose_session(menu=menu, operation="archive"),
            ),
            (
                Choice(_DELETE_SESSION_ACTION, "Delete session", group="Sessions"),
                lambda menu: self.session_menu.choose_session(menu=menu, operation="delete"),
            ),
            setting(
                "tasks.list", "Manage tasks", "Tasks", self.tasks.choose_tasks, shortcut="tasks"
            ),
            setting("tasks.refresh", "Refresh tasks", "Tasks", lambda menu: self.refresh_tasks()),
            setting(
                "tasks.create", "+ task", "Tasks", self.tasks.configure_task, alias="Create task"
            ),
            setting(
                "queued_inputs.delivery",
                "Queued messages",
                "Settings",
                self.configuration.configure_queued_inputs,
            ),
            setting(
                "compaction.policy",
                "Context compaction",
                "Settings",
                self.configuration.configure_compaction,
            ),
            setting("prompts.manage", "Prompts", "Settings", self.prompts.configure_prompts),
            setting("data.transfer", "Data transfer", "Settings", self.data_transfer.choose),
            setting("tools.configure", "Tool", "Settings", self.configuration.configure_tools),
            setting(
                "providers.list", "Manage providers", "Providers", self.providers.choose_providers
            ),
            setting(
                "providers.endpoints.list",
                "Manage endpoints",
                "Providers",
                lambda menu: self.providers.endpoints.choose_endpoint_action("list", menu=menu),
            ),
            setting(
                "providers.endpoints.use",
                "Set default endpoint",
                "Providers",
                lambda menu: self.providers.endpoints.choose_endpoint_action("use", menu=menu),
            ),
            setting(
                "providers.add",
                "+ provider",
                "Providers",
                self.providers.add_provider,
                alias="Add provider",
            ),
            setting(
                "providers.endpoints.add",
                "+ endpoint",
                "Providers",
                lambda menu: self.providers.endpoints.choose_endpoint_action("add", menu=menu),
                alias="Add endpoint",
            ),
            setting(
                "plugins.list",
                "Manage plugins",
                "Plugins",
                self.plugins.choose_plugins,
                shortcut="plugins",
            ),
            setting(
                "plugins.install",
                "+ plugin",
                "Plugins",
                self.plugins.install_plugin,
                alias="Install plugin",
            ),
            setting(
                "agents.policy",
                "Subagent permissions",
                "Subagents",
                self.agents.configure_agent_policy,
            ),
            setting(
                "agents.list", "Manage subagents", "Subagents", self.agents.choose_agent_definitions
            ),
            setting(
                "agents.create",
                "+ subagent",
                "Subagents",
                self.agents.configure_agent_definition,
                alias="Create subagent",
            ),
            setting("mcp.list", "MCP servers", "MCP", self.mcp.choose_mcp, alias="Manage MCPs"),
            setting(
                "mcp.add",
                "+ server",
                "MCP",
                self.mcp.configure_mcp,
                alias="Add server\nAdd MCP server\n+ mcp",
            ),
            setting(
                "skills.sources", "Skill sources", "Skills", self.skills.configure_skill_sources
            ),
            setting(
                "skills.list",
                "Manage skills",
                "Skills",
                self.skills.choose_skills,
                shortcut="skills",
            ),
        )

    def navigation_handlers(
        self,
    ) -> dict[MenuDestination, MenuPage]:
        """Route global menu shortcuts through the current menu surface."""

        menus: dict[MenuDestination, MenuPage] = {
            _MENU_ACTIONS: self.choose_action,
            _MENU_SESSIONS: self.session_menu.choose_session,
            _MENU_HELP: self.choose_help,
        }
        if self.session_menu.session.allows("manage"):
            menus.update(
                {
                    _MENU_PLUGINS: self.plugins.choose_plugins,
                    _MENU_TASKS: self.tasks.choose_tasks,
                    _MENU_SKILLS: self.skills.choose_skills,
                }
            )
        return menus

    def request_menu_navigation(self, destination: MenuDestination) -> None:
        menus = self.navigation_handlers()
        if destination not in menus:
            return
        menu = self.host.active_navigation_menu()
        if menu is None and self.host.modal_open():
            return
        if menu is not None and menu.navigation_id == destination:
            return
        self.end_navigation()

        async def navigate() -> None:
            active = self.host.active_navigation_menu()
            await menus[destination](menu=active, switch=active is not None)

        _worker: Worker[None] = self.nav.start(navigate, exclusive=True, group="navigation")

    async def choose_action(
        self,
        *,
        menu: ChoiceScreen | None = None,
        switch: bool = False,
    ) -> None:
        choices = self.action_choices()

        async def refresh_actions() -> tuple[Choice, ...]:
            return self.action_choices()

        async def select_action(selected: str) -> tuple[Choice, ...] | None:
            source_id = self.nav.client.selection.session_id
            action_id = selected.removeprefix(_RECENT_ACTION_PREFIX)
            await self.remember_action(action_id)
            callbacks = {choice.value: callback for choice, callback in self.menu_actions()}
            if action_id in callbacks:

                async def invoke() -> None:
                    result = callbacks[action_id](menu=action_screen)
                    if isawaitable(result):
                        await result

                if action_id.startswith(_SYSTEM_SETTING_ACTION_PREFIX):
                    await self.nav.start(invoke, exclusive=True, group="navigation").wait()
                else:
                    await invoke()
                return None
            if action_id == _INPUT_DRAFT_MEMORY_ACTION:
                worker: Worker[bool] = self.nav.start(
                    partial(
                        self.set_draft_memory,
                        "disable"
                        if self.display.preferences.input_draft_memory_enabled
                        else "enable",
                    ),
                    group="input-draft-memory",
                )
                await asyncio.shield(worker.wait())
                return self.action_choices()

            commands = {c.value: dest for c, dest in self.commands.menu_commands()}
            if action_id not in commands:
                return None
            if destination := commands[action_id]:
                await self.navigation_handlers()[destination](menu=action_screen, switch=False)
                return None
            action_screen.dismiss(None)
            await self.dispatch(action_id, source_id)
            return None

        action_screen = open_navigation_menu(
            self.nav.show,
            menu,
            switch=switch,
            navigation_id=_MENU_ACTIONS,
            retain_for_switching=True,
            title="ACTIONS",
            placeholder="Type an action…",
            choices=choices,
            on_select=select_action,
            on_refresh=refresh_actions,
        )

    def action_choices(self) -> tuple[Choice, ...]:
        """Project Actions from the current preferences and visual theme."""

        entries = self.menu_actions()
        actions = tuple(
            sorted(
                (
                    Choice.toggle(
                        _INPUT_DRAFT_MEMORY_ACTION,
                        "Remember drafts",
                        self.display.preferences.input_draft_memory_enabled,
                        group="Settings",
                    ),
                    *(choice for choice, _ in self.commands.menu_commands()),
                    *(choice for choice, _ in entries),
                ),
                key=lambda choice: _ACTION_GROUP_RANK[choice.group],
            )
        )
        return (*self.recent_action_choices(actions), *actions)

    def recent_action_choices(self, actions: tuple[Choice, ...]) -> tuple[Choice, ...]:
        actions_by_id = {action.value: action for action in actions}
        recent = tuple(
            actions_by_id[action_id]
            for action_id in self.display.preferences.recent_actions
            if action_id in actions_by_id
        )
        if len(recent) < 3:
            return ()
        return tuple(
            replace(
                action,
                value=f"{_RECENT_ACTION_PREFIX}{action.value}",
                group="Recent",
            )
            for action in recent
        )

    async def remember_action(self, action_id: str) -> None:
        """Persist a distinct three-entry MRU using canonical action IDs."""

        try:
            await self.display.update_preferences(recent_action=action_id)
        except OuroError as exc:
            _LOG.warning("Could not persist recent TUI actions: %s", exc)

    async def remember_workspace(self, workspace: str) -> None:
        """Persist a distinct twenty-entry MRU using resolved workspace paths."""

        try:
            await self.display.update_preferences(recent_workspace=workspace)
        except OuroError as exc:
            _LOG.warning("Could not persist recent TUI workspaces: %s", exc)
            self.nav.notify_error(exc, title="Could not save recent workspaces", severity="warning")

    async def clear_recent_workspaces(self) -> None:
        """Clear the TUI-owned workspace MRU without changing the active workspace."""

        try:
            if not await self.display.update_preferences(recent_workspaces=()):
                self.nav.notify("Your recent workspace list is already empty.", markup=False)
                return
        except OuroError as exc:
            _LOG.warning("Could not clear recent TUI workspaces: %s", exc)
            self.nav.notify_error(
                exc, title="Could not clear recent workspaces", severity="warning"
            )
            return
        self.nav.notify("Cleared your recent workspace list.", markup=False)

    async def choose_help(
        self,
        *,
        menu: ChoiceScreen | None = None,
        switch: bool = False,
    ) -> None:
        choices = self.commands.help_rows()
        hint = self.nav.theme().inline_separator.join(("↑/↓ move", "←/→ group", "Esc back"))

        async def keep_help_open(_selected: str) -> None:
            return None

        open_navigation_menu(
            self.nav.show,
            menu,
            switch=switch,
            navigation_id=_MENU_HELP,
            title="KEYBOARD HELP",
            placeholder="Filter shortcuts and commands…",
            choices=choices,
            on_select=keep_help_open,
            interaction_hint=hint,
        )
