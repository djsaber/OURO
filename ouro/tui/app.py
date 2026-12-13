import asyncio
import logging
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.driver import Driver
from textual.geometry import Size
from textual.message import Message
from textual.screen import Screen
from textual.widgets import TextArea
from textual.worker import Worker

from ouro.kernel.session import ApprovalMode as SessionApprovalMode
from ouro.kernel.session import InteractionMode
from ouro.local import resolve_home
from ouro.tui.runtime.client import HostClient
from ouro.tui.runtime.models import (
    TuiLifecycleStatus,
)
from ouro.tui.terminal.driver import terminal_driver, write_system_clipboard
from ouro.tui.terminal.rendering import HostScreen
from ouro.tui.terminal.startup import TerminalStartup, startup_driver, startup_screen_class
from ouro.tui.terminal.styles import _OURO_TUI_CSS, MENU_CSS
from ouro.tui.terminal.theme import TuiTheme
from ouro.tui.ui.menu_parts import MenuDestination
from ouro.tui.ui.widgets import BrandHeader, StatusLine
from ouro.tui.workspace.assembly import Workspace
from ouro.tui.workspace.composer.input import COMPOSER_MAX_HEIGHT, COMPOSER_MIN_HEIGHT, Composer
from ouro.tui.workspace.composer.popup import (
    COMMAND_POPUP_MAX_HEIGHT,
    COMMAND_POPUP_MIN_HEIGHT,
    CommandPopup,
)
from ouro.tui.workspace.composer.surface import WelcomePanel
from ouro.tui.workspace.conversation.history import MessageSourceRequested, ToolNavigationRequested
from ouro.tui.workspace.conversation.view import ConversationView
from ouro.tui.workspace.interactions.approval import (
    INTERACTION_PANEL_MAX_HEIGHT,
    INTERACTION_PANEL_MIN_HEIGHT,
)
from ouro.tui.workspace.interactions.bar import InteractionBar
from ouro.tui.workspace.interactions.plan import PlanConfirmationPanel
from ouro.tui.workspace.interactions.questions import AskUserPanel
from ouro.tui.workspace.navigation import SessionNavigationPanel
from ouro.tui.workspace.welcome import (
    ThemePackage,
)
from ouro.tui.workspace.window import load_window

if TYPE_CHECKING:
    from ouro.server.client import EngineClient

_LOG = logging.getLogger(__name__)
StartupScreen = startup_screen_class()


class LifecycleStatusReceived(Message):
    def __init__(self, status: TuiLifecycleStatus) -> None:
        super().__init__()
        self.status = status


def _key(
    key: str, action: str, title: str, display: str | None = None, *, priority: bool = True
) -> Binding:
    return Binding(key, action, title, show=False, key_display=display, priority=priority)


class OuroTuiApp(App[int]):
    TITLE = "OURO"
    SUB_TITLE = "Agent"
    ENABLE_COMMAND_PALETTE = False
    CSS = _OURO_TUI_CSS + MENU_CSS
    BINDINGS = [
        _key("ctrl+n", "new_session", "New session", "Ctrl+N"),
        _key("ctrl+o", "menu('sessions')", "Sessions", "Ctrl+O"),
        _key("ctrl+s", "menu('skills')", "Skills", "Ctrl+S"),
        _key("ctrl+t", "menu('tasks')", "Tasks", "Ctrl+T"),
        _key("alt+p", "menu('plugins')", "Plugins", "Alt+P"),
        _key("alt+t", "cycle_thinking", "Cycle model thinking", "Alt+T"),
        _key("alt+a", "cycle_approval", "Cycle session approval", "Alt+A"),
        _key("ctrl+p", "menu('actions')", "Actions", "Ctrl+P"),
        _key("alt+home", "scroll_transcript('conversation_top')", "Conversation top"),
        _key("alt+end", "scroll_transcript('conversation_bottom')", "Conversation bottom"),
        _key(
            "alt+up",
            "scroll_transcript('previous_user_message')",
            "Previous user message",
            priority=False,
        ),
        _key(
            "alt+down",
            "scroll_transcript('next_user_message')",
            "Next user message",
            priority=False,
        ),
        _key("alt+left", "node(-1)", "Previous session node"),
        _key("alt+right", "node(1)", "Next session node"),
        _key("ctrl+c", "copy_or_abort", "Copy / stop task", "Ctrl+C"),
        _key("ctrl+q", "quit", "Quit"),
        _key("f1", "menu('help')", "Help", "F1"),
    ]

    def __init__(
        self,
        *,
        home: str | Path | None = None,
        system_prompt: str | None = None,
        approval_mode: SessionApprovalMode = "inherit",
        interaction_mode: InteractionMode = "interactive",
        resume_session_id: str | None = None,
        theme: TuiTheme | None = None,
        welcome_packages: tuple[ThemePackage, ...] = (),
        client: EngineClient | None = None,
        startup: TerminalStartup | None = None,
    ) -> None:
        home = home if home is not None or client is None else client.home
        self.startup_terminal = startup
        self.input_surface: WelcomePanel | None = None

        def publish(status: TuiLifecycleStatus) -> None:
            if not self.state.closing:
                self.post_message(LifecycleStatusReceived(status))

        self.client = HostClient(
            publish,
            home=resolve_home(home),
            system_prompt=system_prompt,
            approval_mode=approval_mode,
            interaction_mode=interaction_mode,
            publish_status_changed=lambda: self.window.configuration_status_changed(),
            client=client,
        )

        self.window = load_window(self, self.client, home, theme, welcome_packages)
        self.state = self.window.state
        super().__init__()
        self.startup_screen = StartupScreen()
        self.console.push_theme(self.window.theme.rich_theme())
        self.workspace = Workspace(
            self.window, home, resume_session_id, self.startup_screen.show_error
        )

    @property
    def tui_theme(self) -> TuiTheme:
        return self.window.theme

    def get_css_variables(self) -> dict[str, str]:
        return {
            **super().get_css_variables(),
            **self.window.theme.css_variables(),
            "command-popup-min-height": str(COMMAND_POPUP_MIN_HEIGHT),
            "command-popup-max-height": str(COMMAND_POPUP_MAX_HEIGHT),
            "interaction-panel-min-height": str(INTERACTION_PANEL_MIN_HEIGHT),
            "interaction-panel-max-height": str(INTERACTION_PANEL_MAX_HEIGHT),
            "composer-min-height": str(COMPOSER_MIN_HEIGHT),
            "composer-max-height": str(COMPOSER_MAX_HEIGHT),
        }

    def compose(self) -> ComposeResult:
        header = BrandHeader(
            initial_context=self.state.session.title,
            initial_workspace=self.state.status.workspace,
        )
        header.display = False
        yield header
        with Vertical(id="main"):
            yield ConversationView(
                reasoning_expanded=self.state.display.preferences.reasoning_expanded,
                show_harness_messages=self.state.display.preferences.show_harness_messages,
                collapse_traces=self.state.display.preferences.collapse_traces,
                welcome_state_changed=self.window.apply_welcome_mode,
                system_status_changed=self.window.set_welcome_system_status,
            )
            self.input_surface = WelcomePanel(welcome_style=self.window.welcome_style)
            yield self.input_surface

    def get_driver_class(self) -> type[Driver]:
        driver_class = terminal_driver(super().get_driver_class())
        if self.startup_terminal is not None:
            return startup_driver(driver_class, self.startup_terminal)
        return driver_class

    def get_default_screen(self) -> Screen:
        return HostScreen(
            self._begin_host_close,
            self._resize_input_surface,
            clipboard_writer=write_system_clipboard,
        )

    def _resize_input_surface(self, size: Size) -> None:
        if self.input_surface is not None:
            self.input_surface.set_viewport_size(size)

    async def on_mount(self) -> None:
        await self.push_screen(self.startup_screen)
        composer = self.query_one(Composer)
        popup = self.query_one(CommandPopup)
        composer.set_suggestion_resolver(
            lambda: self.workspace.completion.command_suggestion(composer, popup)
        )
        composer.command_matches = partial(self.workspace.completion.matches_command, composer)
        composer.command_session_id = lambda: self.client.selection.session_id
        composer.disabled = True
        _worker: Worker[None] = self.run_worker(
            self.workspace.start_application, name="tui-start", exclusive=True
        )
        self.workspace.show_warnings()

    async def on_unmount(self) -> None:
        self._begin_host_close()
        await asyncio.gather(
            *(worker.wait() for worker in self.workers if worker.group == "mcp-status"),
            return_exceptions=True,
        )
        await self.workspace.close()

    def _begin_host_close(self) -> None:
        if self.state.closing:
            return
        self.state.closing = True
        if self.state.session.observation is not None:
            self.state.session.observation.close()
            self.state.session.observation = None
        if self.state.session.tree is not None:
            self.state.session.tree.close()
            self.state.session.tree = None
        self.state.session.nodes.clear()
        self.workers.cancel_all()

    def on_lifecycle_status_received(self, message: LifecycleStatusReceived) -> None:
        if self.window.activity_override is None:
            self.query_one(StatusLine).indicator.set_activity(message.status.activity)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if self.state.starting:
            return action == "quit"
        if action == "focus_previous":
            return False
        return super().check_action(action, parameters)

    async def action_quit(self) -> None:
        if self.state.starting:
            if self.state.closing:
                return
            self.startup_screen.show_exiting()
            workers = tuple(self.workers)
            self._begin_host_close()
            await asyncio.gather(*(worker.wait() for worker in workers), return_exceptions=True)
        self.exit(0)

    async def on_event(self, event: events.Event) -> None:
        if isinstance(event, events.Paste) and await self.workspace.inputs.handle_paste(event):
            return
        await super().on_event(event)

    def action_menu(self, destination: MenuDestination) -> None:
        self.workspace.actions.request_menu_navigation(destination)

    def action_node(self, direction: int) -> None:
        self.workspace.history.navigate_session_node(direction)

    def action_scroll_transcript(self, destination: str) -> None:
        if destination == "conversation_top":
            self.workspace.history.action_conversation_top()
        elif destination == "conversation_bottom":
            self.workspace.history.action_conversation_bottom()
        elif destination == "previous_user_message":
            self.workspace.history.action_previous_user_message()
        else:
            self.workspace.history.action_next_user_message()

    def action_new_session(self) -> None:
        self.workspace.history.action_new_session()

    async def action_cycle_thinking(self) -> None:
        await self.workspace.models.action_cycle_thinking()

    async def action_cycle_approval(self) -> None:
        await self.workspace.models.action_cycle_approval()

    async def action_copy_or_abort(self) -> None:
        await self.workspace.commands.action_copy_or_abort()

    @on(Composer.Submitted)
    @on(Composer.AttachmentRequested)
    @on(Composer.AttachmentToggled)
    @on(TextArea.Changed)
    @on(TextArea.SelectionChanged)
    @on(Composer.CommandSubmitted)
    @on(Composer.CommandNavigated)
    @on(Composer.CommandDismissed)
    def _editor_event(
        self,
        message: Composer.Submitted
        | Composer.AttachmentRequested
        | Composer.AttachmentToggled
        | TextArea.Changed
        | TextArea.SelectionChanged
        | Composer.CommandSubmitted
        | Composer.CommandNavigated
        | Composer.CommandDismissed,
    ) -> None:
        if isinstance(message, Composer.Submitted):
            self.workspace.inputs.on_composer_submitted(message)
        elif isinstance(message, Composer.AttachmentRequested):
            self.workspace.completion.on_composer_attachment_requested(message)
        elif isinstance(message, Composer.AttachmentToggled):
            self.workspace.completion.on_composer_attachment_toggled(message)
        elif isinstance(message, TextArea.Changed):
            self.workspace.completion.on_text_area_changed(message)
        elif isinstance(message, TextArea.SelectionChanged):
            self.workspace.completion.on_text_area_selection_changed(message)
        elif isinstance(message, Composer.CommandSubmitted):
            self.workspace.commands.on_composer_command_submitted(message)
        elif isinstance(message, Composer.CommandNavigated):
            self.workspace.completion.on_composer_command_navigated(message)
        elif isinstance(message, Composer.CommandDismissed):
            self.workspace.completion.on_composer_command_dismissed(message)

    @on(InteractionBar.Decision)
    @on(AskUserPanel.Completed)
    @on(AskUserPanel.FreeformRequested)
    @on(PlanConfirmationPanel.Completed)
    @on(PlanConfirmationPanel.FeedbackRequested)
    def _interaction_event(
        self,
        message: InteractionBar.Decision
        | AskUserPanel.Completed
        | AskUserPanel.FreeformRequested
        | PlanConfirmationPanel.Completed
        | PlanConfirmationPanel.FeedbackRequested,
    ) -> None:
        if isinstance(message, InteractionBar.Decision):
            self.workspace.interactions.on_interaction_bar_decision(message)
        elif isinstance(message, AskUserPanel.Completed):
            self.workspace.interactions.on_ask_user_panel_completed(message)
        elif isinstance(message, AskUserPanel.FreeformRequested):
            self.workspace.interactions.on_ask_user_panel_freeform_requested(message)
        elif isinstance(message, PlanConfirmationPanel.Completed):
            self.workspace.interactions.on_plan_confirmation_panel_completed(message)
        elif isinstance(message, PlanConfirmationPanel.FeedbackRequested):
            self.workspace.interactions.on_plan_confirmation_panel_feedback_requested(message)

    @on(SessionNavigationPanel.NavigationRequested)
    @on(MessageSourceRequested)
    @on(ToolNavigationRequested)
    @on(ConversationView.HistoryTopReached)
    async def _navigation_event(
        self,
        message: SessionNavigationPanel.NavigationRequested
        | MessageSourceRequested
        | ToolNavigationRequested
        | ConversationView.HistoryTopReached,
    ) -> None:
        if isinstance(message, SessionNavigationPanel.NavigationRequested):
            self.workspace.history.on_session_navigation_panel_navigation_requested(message)
        elif isinstance(message, MessageSourceRequested):
            self.workspace.history.on_message_source_requested(message)
        elif isinstance(message, ToolNavigationRequested):
            await self.workspace.history.on_tool_navigation_requested(message)
        elif isinstance(message, ConversationView.HistoryTopReached):
            self.workspace.history.on_conversation_view_history_top_reached(message)
