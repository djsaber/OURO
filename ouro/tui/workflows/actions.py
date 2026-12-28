import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import replace
from functools import partial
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
from ouro.tui.workflows.settings import SYSTEM_SETTING_ACTIONS, ConfigurationWorkflows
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


class CommandHelp(Protocol):
    def help_rows(self) -> tuple[Choice, ...]: ...
    def command_title(self, name: str) -> str: ...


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

    async def run_system_setting(
        self,
        action_id: str,
        *,
        menu: ChoiceScreen,
    ) -> None:
        if action_id == "tasks.list":
            await self.tasks.choose_tasks(menu=menu)
        elif action_id == "tasks.create":
            await self.tasks.configure_task(menu=menu)
        elif action_id == "tasks.refresh":
            await self.host.sync_task_status()
            self.nav.notify(
                self.host.task_error or "Task status updated",
                severity="error" if self.host.task_error else "information",
                markup=False,
            )
        elif action_id == "data.transfer":
            self.data_transfer.choose(menu=menu)
        elif action_id == "prompts.manage":
            await self.prompts.configure_prompts(menu=menu)
        elif action_id == "tools.configure":
            await self.configuration.configure_tools(menu=menu)
        elif action_id == "agents.list":
            await self.agents.choose_agent_definitions(menu=menu)
        elif action_id == "agents.policy":
            await self.agents.configure_agent_policy(menu=menu)
        elif action_id == "agents.create":
            await self.agents.configure_agent_definition(menu=menu)
        elif action_id == "providers.list":
            await self.providers.choose_providers(menu=menu)
        elif action_id == "providers.add":
            await self.providers.add_provider(menu=menu)
        elif action_id.startswith("providers.endpoints."):
            await self.providers.endpoints.choose_endpoint_action(
                action_id.removeprefix("providers.endpoints."),
                menu=menu,
            )
        elif action_id == "plugins.list":
            await self.plugins.choose_plugins(menu=menu)
        elif action_id == "plugins.install":
            await self.plugins.install_plugin(menu=menu)
        elif action_id == "mcp.list":
            await self.mcp.choose_mcp(menu=menu)
        elif action_id == "mcp.add":
            await self.mcp.configure_mcp(menu=menu)
        elif action_id == "skills.list":
            await self.skills.choose_skills(menu=menu)
        elif action_id == "skills.sources":
            await self.skills.configure_skill_sources(menu=menu)
        elif action_id == "queued_inputs.delivery":
            await self.configuration.configure_queued_inputs(menu=menu)
        elif action_id == "compaction.policy":
            await self.configuration.configure_compaction(menu=menu)
        else:
            self.nav.notify(
                "This settings action is unavailable. Choose an action from the menu.",
                severity="error",
                markup=False,
            )

    def request_menu_navigation(self, destination: MenuDestination) -> None:
        """Route global menu shortcuts through the current menu surface."""

        if self.session_menu.session.read_only and destination in {"plugins", "tasks", "skills"}:
            return
        menu = self.host.active_navigation_menu()
        if menu is None and self.host.modal_open():
            return
        if menu is not None and menu.navigation_id == destination:
            return
        self.end_navigation()

        async def navigate() -> None:
            active_menu = self.host.active_navigation_menu()
            if destination == _MENU_ACTIONS:
                await self.choose_action(
                    menu=active_menu,
                    switch=active_menu is not None,
                )
            elif destination == _MENU_PLUGINS:
                await self.plugins.choose_plugins(
                    menu=active_menu,
                    switch=active_menu is not None,
                )
            elif destination == _MENU_SESSIONS:
                await self.session_menu.choose_session(
                    menu=active_menu,
                    switch=active_menu is not None,
                )
            elif destination == _MENU_TASKS:
                await self.tasks.choose_tasks(menu=active_menu, switch=active_menu is not None)
            elif destination == _MENU_SKILLS:
                await self.skills.choose_skills(menu=active_menu, switch=active_menu is not None)
            elif destination == _MENU_HELP:
                await self.choose_help(menu=active_menu, switch=active_menu is not None)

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
            if action_id.startswith(_SYSTEM_SETTING_ACTION_PREFIX):
                await self.nav.start(
                    partial(
                        self.run_system_setting,
                        action_id.removeprefix(_SYSTEM_SETTING_ACTION_PREFIX),
                        menu=action_screen,
                    ),
                    exclusive=True,
                    group="navigation",
                ).wait()
                return None
            if action_id == _SESSION_GROUPING_ACTION:
                await self.display_menu.choose_session_grouping(menu=action_screen)
                return None
            if action_id == _THEME_ACTION:
                await self.themes.choose_theme(menu=action_screen)
                return None
            if action_id == _DISPLAY_ACTION:
                await self.display_menu.choose_display(menu=action_screen)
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

            if action_id == "/sessions":
                await self.session_menu.choose_session(menu=action_screen)
                return None
            if action_id == _RENAME_SESSION_ACTION:
                await self.session_menu.choose_session(menu=action_screen, operation="rename")
                return None
            if action_id == _ARCHIVE_SESSION_ACTION:
                await self.session_menu.choose_session(menu=action_screen, operation="archive")
                return None
            if action_id == _DELETE_SESSION_ACTION:
                await self.session_menu.choose_session(menu=action_screen, operation="delete")
                return None
            if action_id == "/help":
                await self.choose_help(menu=action_screen)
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

        system_actions = tuple(
            Choice(
                f"{_SYSTEM_SETTING_ACTION_PREFIX}{action.action_id}",
                action.label,
                trailing=(
                    self.host.shortcut("plugins")
                    if action.action_id == "plugins.list"
                    else self.host.shortcut("tasks")
                    if action.action_id == "tasks.list"
                    else self.host.shortcut("skills")
                    if action.action_id == "skills.list"
                    else ""
                ),
                group=action.group,
                search_alias=action.search_alias,
            )
            for action in SYSTEM_SETTING_ACTIONS
        )
        actions = tuple(
            sorted(
                (
                    Choice(
                        _THEME_ACTION,
                        "Theme",
                        accent=self.nav.theme().accent,
                        trailing=self.nav.theme().label,
                        trailing_swatch=self.nav.theme().accent,
                        group="Settings",
                    ),
                    Choice(_DISPLAY_ACTION, "Display", group="Settings"),
                    Choice.toggle(
                        _INPUT_DRAFT_MEMORY_ACTION,
                        "Remember drafts",
                        self.display.preferences.input_draft_memory_enabled,
                        group="Settings",
                    ),
                    Choice(
                        _SESSION_GROUPING_ACTION,
                        "Session grouping",
                        group="Settings",
                    ),
                    self.command_action_choice("/new", "Sessions", "new_session"),
                    self.command_action_choice("/sessions", "Sessions", "sessions"),
                    Choice(_RENAME_SESSION_ACTION, "Rename session", group="Sessions"),
                    Choice(_ARCHIVE_SESSION_ACTION, "Archive session", group="Sessions"),
                    Choice(_DELETE_SESSION_ACTION, "Delete session", group="Sessions"),
                    *system_actions,
                    self.command_action_choice("/help", "Support", "help"),
                ),
                key=lambda choice: _ACTION_GROUP_RANK[choice.group],
            )
        )
        if self.session_menu.session.read_only:
            actions = tuple(
                action
                for action in actions
                if action.value
                in {
                    _THEME_ACTION,
                    _DISPLAY_ACTION,
                    _INPUT_DRAFT_MEMORY_ACTION,
                    _SESSION_GROUPING_ACTION,
                    "/new",
                    "/sessions",
                    "/help",
                }
            )
        return (*self.recent_action_choices(actions), *actions)

    def command_action_choice(
        self,
        command_name: str,
        group: str,
        shortcut_action: str | None = None,
    ) -> Choice:

        return Choice(
            command_name,
            self.commands.command_title(command_name),
            trailing=(self.host.shortcut(shortcut_action) if shortcut_action is not None else ""),
            group=group,
        )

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
