"""Active interaction presentation and panel switching."""

import json
from time import monotonic

from rich.syntax import Syntax
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.message import Message
from textual.widgets import Static

from ouro.tui.runtime.models import PendingInteraction
from ouro.tui.terminal.theme import theme_for
from ouro.tui.workspace.interactions.approval import (
    INTERACTION_PANEL_MAX_HEIGHT,
    INTERACTION_PANEL_MIN_HEIGHT,
    ApprovalPanel,
)

_OPENING_GUARD_SECONDS = 0.25


class InteractionBar(ApprovalPanel):
    """Tool approval projected through the shared approval panel."""

    BINDINGS = [
        Binding("pageup", "page_up", show=False),
        Binding("pagedown", "page_down", show=False),
        Binding("1", "choose(0)", show=False),
        Binding("2", "choose(1)", show=False),
        Binding("3", "choose(2)", show=False),
    ]

    class Decision(Message):
        def __init__(
            self,
            interaction: PendingInteraction,
            approved: bool,
            *,
            for_session: bool,
            reason: str | None,
        ) -> None:
            super().__init__()
            self.interaction = interaction
            self.approved = approved
            self.for_session = for_session
            self.reason = reason

    def __init__(self) -> None:
        super().__init__(
            panel_id="interaction-bar",
            title_id="interaction-title",
            controls_id="interaction-controls",
        )
        self._summary = Static(id="interaction-summary")
        self._arguments = Static(id="approval-json")
        self.document = VerticalScroll(self._arguments, id="approval-arguments", can_focus=False)
        self.editing_reason = False
        self._short_hint = False
        self._accept_after = 0.0
        self.display = False
        self.disabled = True
        self._interaction: PendingInteraction | None = None
        self._identity: tuple[str, str, str, str, int, str | None] | None = None
        self._sequence_owner: tuple[str | None, str, str | None] | None = None
        self._sequence_position = 0
        self._sequence_total = 0

    def compose(self) -> ComposeResult:
        yield self._title
        yield self._summary
        yield self.document
        yield self._controls

    def fit_viewport(self, width: int, available: int) -> None:
        height = min(INTERACTION_PANEL_MAX_HEIGHT, available)
        compact = height < 12
        self.set_class(compact, "compact")
        self.styles.min_height = min(INTERACTION_PANEL_MIN_HEIGHT, height)
        self.styles.max_height = height
        # Heading, name, three decisions and hint. Normal layout also has
        # two frame rows, two document margins and a gap before the hint.
        self.document.styles.max_height = max(1, height - (6 if compact else 11))
        short_hint = compact or width < 72
        if short_hint != self._short_hint:
            self._short_hint = short_hint
            if self._interaction:
                self._render_approval_controls()

    @property
    def ready(self) -> bool:
        return not self.disabled and monotonic() >= self._accept_after

    @property
    def choices(self) -> tuple[str, ...]:
        if self._interaction is None:
            return ()
        if self._interaction.is_subagent:
            return ("Allow", "Deny")
        return ("Allow", "Allow for session", "Deny")

    @property
    def selected_approved(self) -> bool:
        return self._cursor < len(self.choices) - 1

    def show_interaction(
        self,
        interaction: PendingInteraction | None,
        *,
        pending_count: int = 1,
    ) -> None:
        with self.app.batch_update():
            if interaction is None or interaction.kind != "approval":
                self.display = False
                self.editing_reason = False
                self._interaction = None
                self._identity = None
                self._cursor = 0
                return
            if interaction == self._interaction:
                self.update_pending_count(pending_count)
                return
            identity = (
                interaction.session_id,
                interaction.run_id,
                interaction.batch_id,
                interaction.tool_call_id,
                interaction.attempt,
                interaction.wait_id,
            )
            if identity != self._identity:
                self._cursor = 0
                self.editing_reason = False
                self._accept_after = float("inf")
                self.call_after_refresh(self._arm, interaction)
                self.document.scroll_home(animate=False)
                self.scroll_home(animate=False)
                batch = interaction.batch_id
                owner = (interaction.session_id, interaction.run_id, batch)
                if owner != self._sequence_owner or self._sequence_position >= self._sequence_total:
                    self._sequence_owner = owner
                    self._sequence_position = 1
                    self._sequence_total = max(1, pending_count)
                else:
                    self._sequence_position += 1
                    self._sequence_total = max(
                        self._sequence_total,
                        self._sequence_position + max(1, pending_count) - 1,
                    )
            self._interaction = interaction
            self._identity = identity
            self.disabled = False
            self.display = True
            self._render_approval()

    def _arm(self, interaction: PendingInteraction) -> None:
        if self._interaction == interaction:
            self._accept_after = monotonic() + _OPENING_GUARD_SECONDS

    def update_pending_count(self, pending_count: int) -> None:
        if self._interaction is None:
            return
        total = max(
            self._sequence_total,
            self._sequence_position + max(1, pending_count) - 1,
        )
        if total != self._sequence_total:
            self._sequence_total = total
            self._render_progress()

    def resume(self) -> None:
        if self._interaction is None:
            return
        with self.app.batch_update():
            self.disabled = False
            self.display = True

    def refresh_theme(self) -> None:
        self._render_approval()

    def _scroll_approval_selection_into_view(self) -> None:
        row = self._controls.region.y - self.content_region.y + self._cursor
        if row < 0 or row >= self.content_size.height:
            self.scroll_relative(y=row - self.content_size.height // 2, animate=False)

    def action_page_up(self) -> None:
        if self.scroll_y > 0:
            self.scroll_home(animate=False)
        elif self.document.scroll_y > 0:
            self.document.scroll_page_up(animate=False)
        else:
            super().action_page_up()

    def action_page_down(self) -> None:
        if self.document.scroll_y < self.document.max_scroll_y:
            self.document.scroll_page_down(animate=False)
        else:
            super().action_page_down()

    def set_reason_focus(self, editing: bool) -> None:
        if self.editing_reason != editing:
            self.editing_reason = editing
            self._render_approval_controls()

    def deny_with_reason(self, value: str) -> None:
        if self.editing_reason and (reason := value.strip()):
            self._decide(False, reason=reason)

    def action_accept(self) -> None:
        self.action_choose(self._cursor)

    def action_choose(self, index: int) -> None:
        if self.disabled or self.editing_reason or index >= len(self.choices):
            return
        if not self.ready:
            self._accept_after = monotonic() + _OPENING_GUARD_SECONDS
            return
        self._cursor = index
        self._decide(self.selected_approved, for_session=index == 1 and self.selected_approved)

    def _approval_choice_count(self) -> int:
        return len(self.choices)

    def _decide(
        self, approved: bool, *, for_session: bool = False, reason: str | None = None
    ) -> None:
        if self._interaction is None or not self.ready:
            return
        self.disabled = True
        self.post_message(
            self.Decision(self._interaction, approved, for_session=for_session, reason=reason)
        )

    def _render_progress(self) -> None:
        title = (
            f"APPROVAL  {self._sequence_position}/{self._sequence_total}"
            if self._sequence_total > 1
            else "APPROVAL"
        )
        self._render_approval_title(title)

    def _render_approval(self) -> None:
        interaction = self._interaction
        if interaction is None:
            return
        self._render_progress()
        theme = theme_for(self)
        summary = Text()
        if interaction.is_subagent:
            summary.append(
                f"Subagent {interaction.agent_name or interaction.delegation_id}\n",
                style=theme.text_lowlight,
            )
        summary.append(interaction.tool_name, style=f"bold {theme.text_primary}")
        self._summary.update(summary)
        source = json.dumps(interaction.arguments, ensure_ascii=False, indent=2)
        code = Syntax(source, "json", theme=theme.syntax_theme()).highlight(source)
        code.rstrip()
        self._arguments.update(code)
        self._render_approval_controls()

    def _render_approval_controls(self) -> None:
        theme = theme_for(self)
        content = Text(no_wrap=True)
        for index, label in enumerate(self.choices):
            self._append_approval_option(
                content,
                index=index,
                label=f"{index + 1}. {label}",
                description="",
                tone=theme.danger if label == "Deny" else theme.success,
            )
        hints: tuple[str, ...]
        if self.editing_reason:
            hints = ("Enter deny", "Esc/Tab back")
        elif self._short_hint:
            hints = ("Alt+↑↓ JSON", "Enter", "Tab reason")
        else:
            hints = ("Alt+↑/↓ scroll", "↑/↓ move", "Enter choose", "Tab deny with reason")
        if not self._short_hint:
            content.append("\n")
        content.append(theme.inline_separator.join(hints), style=theme.text_lowlight)
        self._controls.update(content)
