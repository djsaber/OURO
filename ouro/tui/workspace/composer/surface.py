"""Welcome-page surface that hosts the shared input composer."""

from textual.containers import Vertical
from textual.geometry import Region, Size

from ouro.tui.runtime.models import TuiSystemStatus
from ouro.tui.runtime.state import InteractionState
from ouro.tui.ui.widgets import StatusLine
from ouro.tui.workspace.composer.input import Composer
from ouro.tui.workspace.composer.popup import (
    COMMAND_POPUP_MAX_HEIGHT,
    COMMAND_POPUP_MIN_HEIGHT,
    CommandChoices,
    CommandPopup,
)
from ouro.tui.workspace.composer.queue import QueuedInputPanel
from ouro.tui.workspace.interactions.approval import (
    INTERACTION_PANEL_MAX_HEIGHT,
    INTERACTION_PANEL_MIN_HEIGHT,
)
from ouro.tui.workspace.interactions.bar import InteractionBar
from ouro.tui.workspace.interactions.questions import AskUserPanel
from ouro.tui.workspace.interactions.review import ReviewPanel
from ouro.tui.workspace.navigation import SessionNavigationPanel
from ouro.tui.workspace.welcome import DEFAULT_WELCOME_STYLE, WELCOME_STYLES, WelcomeStyle
from ouro.tui.workspace.welcome.host import WelcomeHost

_REGULAR_SURFACE_CHROME_HEIGHT = 4


class WelcomePanel(WelcomeHost):
    """Connect welcome page placement to the shared Host interaction surface."""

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
        self.review = ReviewPanel()
        self.navigation = SessionNavigationPanel()
        self.queue = QueuedInputPanel(interaction)
        self.status_line = StatusLine()
        surface = Vertical(
            self.questions,
            self.review,
            self.interaction_bar,
            self.navigation,
            self.command_popup,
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
        available = max(
            1, size.height - _REGULAR_SURFACE_CHROME_HEIGHT - self.composer.projected_height
        )
        if not self.welcome_active:
            self._bound_command_popup(available)
        self.interaction_bar.styles.max_height = min(INTERACTION_PANEL_MAX_HEIGHT, available)
        self.interaction_bar.styles.min_height = min(INTERACTION_PANEL_MIN_HEIGHT, available)
        self.refresh(layout=True)
