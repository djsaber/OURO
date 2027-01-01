"""Welcome-page surface that hosts the shared input composer."""

from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.geometry import Region, Size

from ouro.tui.runtime.models import TuiSystemStatus
from ouro.tui.runtime.state import InteractionState
from ouro.tui.ui.widgets import StatusLine
from ouro.tui.workspace.composer.input import COMPOSER_FRAME_HEIGHT, Composer
from ouro.tui.workspace.composer.popup import (
    COMMAND_POPUP_MAX_HEIGHT,
    COMMAND_POPUP_MIN_HEIGHT,
    CommandChoices,
    CommandPopup,
)
from ouro.tui.workspace.composer.queue import QueuedInputPanel
from ouro.tui.workspace.interactions.bar import InteractionBar
from ouro.tui.workspace.interactions.questions import AskUserPanel
from ouro.tui.workspace.interactions.review import ReviewPanel
from ouro.tui.workspace.navigation import SessionNavigationPanel
from ouro.tui.workspace.welcome import DEFAULT_WELCOME_STYLE, WELCOME_STYLES, WelcomeStyle
from ouro.tui.workspace.welcome.host import WelcomeHost

_REGULAR_SURFACE_CHROME_HEIGHT = 4


class WelcomePanel(WelcomeHost):
    """Connect welcome page placement to the shared Host interaction surface."""

    BINDINGS = [
        Binding("tab", "toggle_reply", show=False, priority=True),
        Binding("escape", "cancel_reply", show=False, priority=True),
        Binding("enter", "submit_reply", show=False, priority=True),
        Binding("left", "move_question(-1)", show=False, priority=True),
        Binding("right", "move_question(1)", show=False, priority=True),
        Binding("alt+up,pageup", "reply_page_up", show=False, priority=True),
        Binding("alt+down,pagedown", "reply_page_down", show=False, priority=True),
    ]

    def __init__(
        self,
        status: TuiSystemStatus | None = None,
        *,
        interaction: InteractionState | None = None,
        choices: CommandChoices | None = None,
        welcome_style: WelcomeStyle = WELCOME_STYLES[DEFAULT_WELCOME_STYLE],
    ) -> None:
        self.command_popup = CommandPopup(choices)
        self.interaction_bar = InteractionBar()
        self.composer = Composer()
        self.composer.display = False
        interaction = interaction or InteractionState()
        self.questions = AskUserPanel()
        self.question_view = VerticalScroll(self.questions, id="question-viewport", can_focus=False)
        self.review = ReviewPanel()
        self.navigation = SessionNavigationPanel()
        self.queue = QueuedInputPanel(interaction)
        self.status_line = StatusLine()
        surface = Vertical(
            self.review,
            self.navigation,
            self.command_popup,
            self.question_view,
            self.interaction_bar,
            self.composer,
            self.queue,
            self.status_line,
            id="interaction-surface",
        )
        surface.styles.height = "auto"
        super().__init__(surface, welcome_style)
        self._status = status or TuiSystemStatus()
        self._viewport_size: Size | None = None

    def on_mount(self) -> None:
        self.set_viewport_size(self.app.screen.size)
        self.watch(self.composer, "virtual_size", self._apply_viewport_constraints, init=False)
        self.watch(self.questions, "question_index", self._question_changed, init=False)
        self.watch(self.queue, "virtual_size", self._apply_viewport_constraints, init=False)
        for widget in (self.composer, self.interaction_bar, self.questions):
            self.watch(widget, "has_focus", self._sync_reply_focus, init=False)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "toggle_reply" and (
            self.interaction_bar.has_focus or self.questions.has_focus
        ):
            return True
        if action in {"toggle_reply", "cancel_reply", "submit_reply"}:
            return self.composer.in_temporary_reply and self.composer.has_focus
        if action == "move_question":
            return (
                self.questions.display
                and not self.questions.has_options
                and self.composer.has_focus
                and not self.composer.text
            )
        if action in {"reply_page_up", "reply_page_down"}:
            return self.questions.has_focus or (
                self.composer.in_temporary_reply and self.composer.has_focus
            )
        return super().check_action(action, parameters)

    def action_move_question(self, offset: int) -> None:
        self.questions.move_question(offset)

    def action_reply_page_up(self) -> None:
        if self.questions.display:
            self.question_view.scroll_page_up(animate=False)
        else:
            self.interaction_bar.action_page_up()

    def action_reply_page_down(self) -> None:
        if self.questions.display:
            self.question_view.scroll_page_down(animate=False)
        else:
            self.interaction_bar.action_page_down()

    def action_toggle_reply(self) -> None:
        if self.composer.has_focus:
            self.action_cancel_reply()
        else:
            self.composer.focus()

    def action_cancel_reply(self) -> None:
        if self.interaction_bar.display:
            self.interaction_bar.focus()
        elif self.questions.has_options:
            self.questions.focus(scroll_visible=False)

    def action_submit_reply(self) -> None:
        if self.interaction_bar.display:
            self.interaction_bar.deny_with_reason(self.composer.text)
        else:
            self.questions.accept_freeform(self.composer.text)

    def sync_reply(self) -> None:
        bar = self.interaction_bar
        active = bar.display or self.questions.display
        if active:
            self.command_popup.hide()
        if not bar.editing_reason and (active or self.composer.in_temporary_reply):
            self.composer.set_temporary_reply(active)
            self._apply_viewport_constraints()
        if bar.display:
            self._set_reason_focus(bar.editing_reason)
        elif self.questions.display:
            self._set_question_focus(self.questions.awaiting_freeform)

    def _question_changed(self) -> None:
        if self.composer.in_temporary_reply and self.questions.display:
            self.question_view.scroll_home(animate=False)
            self.composer.load_text("")
            self._set_question_focus(self.questions.awaiting_freeform)
            if self.questions.awaiting_freeform:
                self.composer.focus()

    def _set_question_focus(self, editing: bool) -> None:
        if not editing and self.questions.awaiting_freeform:
            self.composer.load_text("")
        self.questions.set_reply_focus(editing)
        if not self.questions.has_options:
            placeholder = Composer.FREEFORM_PLACEHOLDER
        elif editing:
            placeholder = "Enter submit · Esc/Tab back"
        else:
            placeholder = "Tab to type a custom reply"
        self.composer.set_plain_placeholder(placeholder)

    def _sync_reply_focus(self) -> None:
        if not self.composer.in_temporary_reply:
            return
        if self.questions.display:
            if self.composer.has_focus or self.questions.has_focus:
                self._set_question_focus(self.composer.has_focus)
        elif self.interaction_bar.display and (
            self.composer.has_focus or self.interaction_bar.has_focus
        ):
            self._set_reason_focus(self.composer.has_focus)

    def _set_reason_focus(self, editing: bool) -> None:
        if not editing and self.interaction_bar.editing_reason:
            self.composer.load_text("")
        self.interaction_bar.set_reason_focus(editing)
        self.composer.set_plain_placeholder(
            "Reason to deny · Esc/Tab back" if editing else "Tab to deny with a reason"
        )

    def set_welcome_mode(self, enabled: bool) -> None:
        super().set_welcome_mode(enabled)
        self.command_popup.styles.overlay = "screen" if enabled else "none"
        if not enabled:
            self.command_popup.styles.offset = (0, 0)
        self._apply_viewport_constraints()

    def set_viewport_size(self, size: Size) -> None:
        if size != self._viewport_size:
            self._viewport_size = size
            self._apply_viewport_constraints()

    def constrain_input(self, region: Region, viewport: Size) -> None:
        above, below = region.y, viewport.height - region.bottom
        place_above = above >= COMMAND_POPUP_MIN_HEIGHT or above >= below
        self._bound_command_popup(max(1, above if place_above else below))
        self.command_popup.styles.offset = (0, "-100%" if place_above else region.height)

    def _bound_command_popup(self, available: int) -> None:
        self.command_popup.styles.max_height = min(COMMAND_POPUP_MAX_HEIGHT, available)
        self.command_popup.styles.min_height = min(COMMAND_POPUP_MIN_HEIGHT, available)

    def _apply_viewport_constraints(self) -> None:
        size = self._viewport_size
        if size is None:
            return
        available = size.height - _REGULAR_SURFACE_CHROME_HEIGHT - self.composer.projected_height
        if self.questions.display and self.queue.display:
            available -= self.queue.outer_size.height
        # Keep the input visible in short terminals.
        compact = self.composer.in_temporary_reply and available < 7
        self.composer.set_class(compact, "compact")
        if compact:
            available += COMPOSER_FRAME_HEIGHT
        available = max(1, available)
        if not self.welcome_active:
            self._bound_command_popup(available)
        self.question_view.styles.max_height = min(18, available)
        self.questions.set_class(available < 11, "compact")
        self.interaction_bar.fit_viewport(size.width, available)
        self.refresh(layout=True)
