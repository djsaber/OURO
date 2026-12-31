"""Document review choices and decision submission."""

from typing import Literal

from pydantic import JsonValue
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.message import Message
from textual.widgets import Static

from ouro.sdk.plugins.interactions import (
    ReviewAction,
    ReviewAnswer,
    ReviewOption,
    ReviewRequest,
)
from ouro.tui.runtime.models import PendingInteraction
from ouro.tui.terminal.theme import theme_for
from ouro.tui.workspace.interactions import ReplyChanged
from ouro.tui.workspace.interactions.approval import ApprovalPanel


class ReviewPanel(ApprovalPanel):
    """Keyboard-first decision workflow for a public document review request."""

    BINDINGS = [
        *ApprovalPanel.BINDINGS,
        Binding("escape", "back", show=False),
    ]

    class Completed(Message):
        def __init__(self, interaction: PendingInteraction | None, answer: JsonValue) -> None:
            super().__init__()
            self.interaction = interaction
            self.answer = answer

    def __init__(self) -> None:
        super().__init__(
            panel_id="review-panel",
            title_id="review-title",
            controls_id="review-controls",
        )
        self.display = False
        self.disabled = True
        self._body = Static(id="review-body")
        self._document = VerticalScroll(
            self._body,
            id="review-document",
            can_focus=False,
        )
        self._request: ReviewRequest | None = None
        self._interaction: PendingInteraction | None = None
        self._action_index = 0
        self._stage: Literal["action", "option", "feedback"] = "action"

    def compose(self) -> ComposeResult:
        yield self._title
        yield self._document
        yield self._controls

    @property
    def awaiting_feedback(self) -> bool:
        return self._stage == "feedback"

    @property
    def selected_action(self) -> str | None:
        if self._request is None or self._stage != "action":
            return None
        return self._request.actions[self._cursor].key

    def show_request(
        self, request: ReviewRequest, interaction: PendingInteraction | None = None
    ) -> None:
        with self.app.batch_update():
            self._request = request
            self._interaction = interaction
            self._stage = "action"
            self._cursor = 0
            self.disabled = False
            self.display = True
            self._render_panel()
            self._document.scroll_home(animate=False)
            self.focus()

    def hide_panel(self) -> None:
        with self.app.batch_update():
            self.display = False
            self._request = None
            self._interaction = None
            self._stage = "action"
            self._cursor = 0

    def resume(self) -> None:
        if self._request is None:
            return
        with self.app.batch_update():
            self.disabled = False
            self.display = True
            self._render_panel()
            if self.awaiting_feedback:
                self.post_message(ReplyChanged(self._interaction, "feedback"))
            else:
                self.focus()

    def accept_feedback(self, value: str) -> None:
        if self.disabled or self._request is None or not self.awaiting_feedback:
            return
        feedback = value.strip()
        if not feedback:
            return
        self._complete(
            ReviewAnswer(self._request.actions[self._action_index].key, feedback=feedback)
        )

    def action_page_up(self) -> None:
        self._document.scroll_page_up(animate=False)

    def action_page_down(self) -> None:
        self._document.scroll_page_down(animate=False)

    def action_accept(self) -> None:
        request = self._request
        if request is None or self.disabled or self._stage == "feedback":
            return
        if self._stage == "option":
            action = request.actions[self._action_index]
            self._complete(ReviewAnswer(action.key, option=action.options[self._cursor].label))
            return
        self._action_index = self._cursor
        action = request.actions[self._cursor]
        if action.feedback:
            self._stage = "feedback"
            self.post_message(ReplyChanged(self._interaction, "feedback"))
        elif len(action.options) > 1:
            self._stage = "option"
            self._cursor = 0
        else:
            self._complete(
                ReviewAnswer(action.key, option=action.options[0].label if action.options else None)
            )
            return
        self._render_controls(request)

    def action_back(self) -> None:
        if self._request is None or self.disabled or self._stage == "action":
            return
        self._stage = "action"
        self._cursor = self._action_index
        self._render_controls(self._request)
        self.post_message(ReplyChanged(self._interaction, None))
        self.focus()

    def refresh_theme(self) -> None:
        self._render_panel()

    def _choices(self) -> tuple[ReviewAction | ReviewOption, ...]:
        if self._request is None:
            return ()
        if self._stage == "action":
            return self._request.actions
        if self._stage == "option":
            return self._request.actions[self._action_index].options
        return ()

    def _approval_choice_count(self) -> int:
        return len(self._choices())

    def _render_approval_controls(self) -> None:
        if self._request is not None:
            self._render_controls(self._request)

    def _complete(self, answer: ReviewAnswer) -> None:
        self.disabled = True
        self.post_message(self.Completed(self._interaction, answer.to_json()))

    def _render_panel(self) -> None:
        request = self._request
        if request is None:
            return
        theme = theme_for(self)
        with self.app.batch_update():
            self._render_approval_title(request.title)
            self._body.update(Text(request.body, style=theme.text_primary))
            self._render_controls(request)

    def _render_controls(self, request: ReviewRequest) -> None:
        theme = theme_for(self)
        content = Text()
        if request.error:
            content.append(f"{request.error}\n\n", style=theme.failure)
        if self._stage == "feedback":
            action = request.actions[self._action_index]
            content.append(action.prompt or "Enter feedback", style=theme.text_lowlight)
            content.append(
                "\n" + theme.inline_separator.join(("Enter submit", "Esc back")),
                style=theme.text_lowlight,
            )
        else:
            if self._stage == "action":
                prompt = request.prompt
            else:
                action = request.actions[self._action_index]
                prompt = action.prompt or "Choose an option"
            content.append(f"{prompt}\n\n", style=theme.text_lowlight)
            for index, option in enumerate(self._choices()):
                self._append_approval_option(
                    content,
                    index=index,
                    label=option.label,
                    description=option.description,
                    tone=theme.accent,
                )
            self._append_approval_hint(
                content,
                leading=("Alt+↑/↓ page",),
                trailing=("Esc back",) if self._stage == "option" else (),
            )
        self._controls.update(content)


def project_review(
    interaction: PendingInteraction,
) -> ReviewRequest | None:
    """Project a typed request; permissions and control ownership remain in the runtime."""

    try:
        return ReviewRequest.from_json(interaction.request)
    except ValueError:
        return None
