"""Structured question presentation and answer submission."""

from pydantic import JsonValue
from rich.text import Text
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.geometry import Region
from textual.message import Message
from textual.reactive import reactive
from textual.widgets import Static

from ouro.tui.runtime.models import PendingInteraction
from ouro.tui.terminal.theme import theme_for
from ouro.tui.workspace.interactions.forms import QuestionField, QuestionForm


class AskUserPanel(Static):
    """Keyboard-first renderer for a Host-projected question form."""

    can_focus = True
    # A new request can replace another at the same index.
    question_index = reactive(0, always_update=True)
    BINDINGS = [
        Binding("up", "previous_option", show=False),
        Binding("down", "next_option", show=False),
        Binding("left", "previous_question", show=False),
        Binding("right", "next_question", show=False),
        Binding("space", "toggle_option", show=False),
        Binding("enter", "accept", show=False),
        Binding("1", "choose(0)", show=False),
        Binding("2", "choose(1)", show=False),
        Binding("3", "choose(2)", show=False),
        Binding("4", "choose(3)", show=False),
    ]

    class Completed(Message):
        def __init__(self, interaction: PendingInteraction | None, answer: JsonValue) -> None:
            super().__init__()
            self.interaction = interaction
            self.answer = answer

    def __init__(self) -> None:
        super().__init__(id="ask-user-panel")
        self.display = False
        self.disabled = True
        self._request: QuestionForm | None = None
        self._interaction: PendingInteraction | None = None
        self._cursor = 0
        self._selected: set[int] = set()
        self._answers: dict[str, tuple[list[str], str]] = {}
        self.awaiting_freeform = False

    def show_request(
        self, request: QuestionForm, interaction: PendingInteraction | None = None
    ) -> None:
        with self.app.batch_update():
            self._request = request
            self._interaction = interaction
            self._answers.clear()
            self.awaiting_freeform = False
            self.disabled = False
            self.display = True
            self._show_question(0)

    def hide_panel(self) -> None:
        with self.app.batch_update():
            self.display = False
            self._request = None
            self._interaction = None
            self.awaiting_freeform = False

    @property
    def has_options(self) -> bool:
        return self._request is not None and bool(self._question.options)

    def resume(self) -> None:
        if self._request is not None:
            self.disabled = False

    def set_reply_focus(self, editing: bool) -> None:
        if self.disabled or not self.has_options or self.awaiting_freeform == editing:
            return
        self.awaiting_freeform = editing
        self._render_question()

    def accept_freeform(self, value: str) -> None:
        if self.disabled or not self.awaiting_freeform or self._request is None:
            return
        if text := value.strip():
            self._finish_question(text)

    def action_previous_option(self) -> None:
        self._move_cursor(-1)

    def action_next_option(self) -> None:
        self._move_cursor(1)

    def action_previous_question(self) -> None:
        self.move_question(-1)

    def action_next_question(self) -> None:
        self.move_question(1)

    def action_toggle_option(self) -> None:
        request = self._request
        if request is None or self.disabled or self.awaiting_freeform:
            return
        if not self._question.multi_select:
            return
        if self._cursor in self._selected:
            self._selected.remove(self._cursor)
        else:
            self._selected.add(self._cursor)
        self._render_question(reveal_cursor=True)

    def action_accept(self) -> None:
        request = self._request
        if request is None or self.disabled or self.awaiting_freeform:
            return
        self._finish_question()

    def action_choose(self, index: int) -> None:
        if (
            self._request is None
            or self.disabled
            or self.awaiting_freeform
            or index >= len(self._question.options)
        ):
            return
        self._cursor = index
        if self._question.multi_select:
            self.action_toggle_option()
            return
        self.action_accept()

    @property
    def _question(self) -> QuestionField:
        assert self._request is not None
        return self._request.questions[self.question_index]

    def _move_cursor(self, offset: int) -> None:
        if self._request is None or self.disabled or self.awaiting_freeform:
            return
        option_count = len(self._question.options)
        self._cursor = (self._cursor + offset) % option_count
        self._render_question(reveal_cursor=True)

    def _finish_question(self, text: str = "") -> None:
        assert self._request is not None
        question = self._question
        choices = [question.options[index].label for index in sorted(self._selected)]
        if not text and not choices:
            choices = [question.options[self._cursor].label]
        if self.question_index + 1 < len(self._request.questions):
            self._answers[question.question_id] = choices, text
            self._show_question(self.question_index + 1)
            return
        answers = {
            key: [*selected, custom] if custom else selected
            for key, (selected, custom) in self._answers.items()
        }
        answers[question.question_id] = [*choices, text] if text else choices
        answer = self._request.encode(answers)
        self.disabled = True
        self.post_message(self.Completed(self._interaction, answer))

    def move_question(self, offset: int) -> None:
        request = self._request
        if request is None or self.disabled or (self.awaiting_freeform and self.has_options):
            return
        target = self.question_index + offset
        if not 0 <= target < len(request.questions):
            return
        if offset > 0 and self._question.question_id not in self._answers:
            return
        self._show_question(target)

    def _show_question(self, index: int) -> None:
        assert self._request is not None
        question = self._request.questions[index]
        choices, _ = self._answers.get(question.question_id, ([], ""))
        selected = {i for i, option in enumerate(question.options) if option.label in choices}
        self._cursor = min(selected, default=0)
        self._selected = selected if question.multi_select else set()
        self.can_focus = bool(question.options)
        self.awaiting_freeform = not question.options
        self.question_index = index
        self._render_question()
        if question.options:
            self.focus()

    def on_resize(self) -> None:
        self._render_question()

    def _render_question(self, *, reveal_cursor: bool = False) -> None:
        request = self._request
        if request is None:
            return
        question = self._question
        total = len(request.questions)
        theme = theme_for(self)
        content = Text()
        content.append(
            f"{question.header.upper()}  {self.question_index + 1}/{total}\n",
            style=f"bold {theme.text_emphasis}",
        )
        compact = self.has_class("compact")
        content.append(question.prompt + ("\n" if compact else "\n\n"), style=theme.text_primary)
        _, custom = self._answers.get(question.question_id, ([], ""))
        if custom:
            previous = Text("Answered: " + " ".join(custom.split()), style=theme.text_lowlight)
            previous.truncate(max(1, self.content_size.width), overflow="ellipsis")
            content.append_text(previous)
            content.append("\n")
        for index, option in enumerate(question.options):
            active = index == self._cursor
            if active and reveal_cursor:
                self._reveal_option(content)
            checked = index in self._selected
            if question.multi_select:
                marker = "[x]" if checked else "[ ]"
            else:
                marker = (
                    theme.selected_choice_marker
                    if active and not custom
                    else theme.unselected_choice_marker
                )
            content.append("› " if active else "  ", style=theme.accent if active else "")
            content.append(
                f"{index + 1}. {marker} {option.label}",
                style=f"bold {theme.text_primary}" if active else "",
            )
            content.append(
                f"  {option.description}\n",
                style=theme.text_lowlight,
            )
        navigation = ("←/→ questions",) if total > 1 else ()
        controls: tuple[str, ...]
        if not question.options:
            controls = (*navigation, "Enter submit")
        elif self.awaiting_freeform:
            controls = ("Enter submit", "Esc/Tab back")
        else:
            choose = (
                ("Space toggle", "Enter continue") if question.multi_select else ("Enter choose",)
            )
            controls = (*navigation, "↑/↓ move", *choose, "Tab custom reply")
            if len(theme.inline_separator.join(controls)) > self.content_size.width:
                controls = (
                    "←/→ ↑/↓" if navigation else "↑/↓",
                    *(("Space",) if question.multi_select else ()),
                    "Enter",
                    "Tab reply",
                )
        hint = Text(theme.inline_separator.join(controls), style=theme.text_lowlight)
        hint.truncate(max(1, self.content_size.width), overflow="ellipsis")
        if not compact and question.options:
            content.append("\n")
        content.append_text(hint)
        self.update(content)

    def _reveal_option(self, preceding: Text) -> None:
        viewport = self.parent
        if isinstance(viewport, VerticalScroll) and viewport.max_scroll_y:
            lines = preceding.wrap(self.app.console, max(1, self.content_size.width))
            # The trailing newline starts the selected option's row.
            row = self.styles.padding.top + len(lines) - 1
            viewport.scroll_to_region(Region(0, row, 1, 1), animate=False, x_axis=False)

    def refresh_theme(self) -> None:
        self._render_question()
