"""Inline editing, multiple choice and confirmation on the shared menu surface."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from textual import events, work
from textual.binding import Binding
from textual.timer import Timer
from textual.widgets import Input

from ouro.tui.terminal.driver import ClipboardReadError, read_system_clipboard
from ouro.tui.terminal.theme import DEFAULT_TUI_THEME, theme_for
from ouro.tui.ui.inputs import InlineEditor, SelectionFilter
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_list import matches_filter
from ouro.tui.ui.menu_parts import (
    Choice,
    ChoiceEditHandler,
    ChoiceRefreshHandler,
    ChoiceTabHandler,
    CredentialEdit,
    MultiChoiceConfirmationHandler,
)


@dataclass(slots=True)
class CredentialEditor:
    source: Literal["inline", "env"]
    buffers: dict[str, str] = field(default_factory=dict, repr=False)

    def switch(self, text: str) -> str:
        self.buffers[self.source] = text
        self.source = "env" if self.source == "inline" else "inline"
        return self.buffers.get(self.source, "")

    @property
    def marker(self) -> str:
        return "[KEY]" if self.source == "inline" else "[ENV]"


class EditableChoiceScreen[ScreenResultT = str](ChoiceScreen[ScreenResultT]):
    """Edit the selected choice label in place without opening another screen."""

    CURSOR_BLINK_INTERVAL = 0.5
    DEFAULT_HINT = DEFAULT_TUI_THEME.inline_separator.join(
        ("↑/↓ move", "←/→ group", "Enter edit", "Esc close")
    )
    BACK_HINT = DEFAULT_TUI_THEME.inline_separator.join(
        ("↑/↓ move", "←/→ group", "Enter edit", "Esc back")
    )
    EDIT_HINT = DEFAULT_TUI_THEME.inline_separator.join(
        ("Type edit", "←/→ cursor", "Enter confirm", "Esc cancel")
    )

    CREDENTIAL_EDIT_HINT = DEFAULT_TUI_THEME.inline_separator.join(
        ("←/→ cursor", "Tab type", "Enter confirm", "Esc cancel")
    )

    MULTILINE_EDIT_HINT = DEFAULT_TUI_THEME.inline_separator.join(
        ("Type edit", "↑/↓/←/→ cursor", "Enter confirm", "Ctrl+Enter new line", "Esc cancel")
    )

    BINDINGS = [
        Binding("ctrl+enter,ctrl+j", "edit('newline')", "New line", show=False, priority=True),
        Binding("home", "edit('home')", "Start", show=False, priority=True),
        Binding("end", "edit('end')", "End", show=False, priority=True),
        Binding("ctrl+u", "edit('clear')", "Clear", show=False, priority=True),
        Binding("backspace", "edit('backspace')", "Erase", show=False, priority=True),
        Binding("delete", "edit('delete')", "Delete", show=False, priority=True),
    ]

    def __init__(
        self,
        *,
        title: str,
        placeholder: str | None,
        choices: tuple[Choice, ...],
        on_save: ChoiceEditHandler,
        description: str = "",
        on_refresh: ChoiceRefreshHandler | None = None,
        on_tab: ChoiceTabHandler | None = None,
        interaction_hint: str | None = None,
    ) -> None:
        super().__init__(
            title=title,
            placeholder=placeholder,
            choices=choices,
            description=description,
            on_refresh=on_refresh,
            on_tab=on_tab,
            interaction_hint=interaction_hint,
        )
        self._on_save = on_save
        self._editing_value: str | None = None

        self.editor = InlineEditor("", 1)
        self.credential: CredentialEditor | None = None
        self._original = ""
        self._edit_cursor_timer: Timer | None = None

    def _credential_value(self, field_id: str) -> CredentialEdit | None:
        return None

    async def _save_credential(
        self, field_id: str, edit: CredentialEdit
    ) -> tuple[Choice, ...] | None:
        raise NotImplementedError

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "edit":
            return self._editing_value is not None and (
                parameters != ("newline",) or self.editor.lines > 1
            )
        if self._editing_value is not None:
            if action == "switch_domain":
                return self.credential is not None
            if action in {"previous_group", "next_group"}:
                return True
        return super().check_action(action, parameters)

    def on_unmount(self) -> None:
        self._stop_edit_cursor()

    def on_resize(self, event: events.Resize) -> None:
        if self._editing_value:
            self.call_after_refresh(self._render_editor)

    def _begin_edit(self, selected: str) -> None:
        choice = self._list.filtered[selected]
        if choice.disabled:
            return
        self._editing_value = self._list.editing = selected
        self._original = choice.edit_value if choice.edit_value is not None else choice.label
        self.editor = InlineEditor(self._original, choice.edit_lines)
        credential = self._credential_value(selected)
        self.credential = CredentialEditor(credential.source) if credential else None
        self.query_one(Input).disabled = True
        self._show_hint(
            self.CREDENTIAL_EDIT_HINT
            if credential
            else self.MULTILINE_EDIT_HINT
            if choice.edit_lines > 1
            else self.EDIT_HINT
        )
        self._edit_cursor_timer = self.set_interval(
            self.CURSOR_BLINK_INTERVAL, self._toggle_edit_cursor
        )
        self._render_editor()

    async def _select_choice(self, selected: str) -> None:
        if self._editing_value is None:
            self._begin_edit(selected)
        elif selected == self._editing_value:
            if self.credential:
                edit = CredentialEdit(self.credential.source, self.editor.text)
                await self._save_edit(self._save_credential(selected, edit), selected=selected)
            elif self.editor.text == self._original:
                self._finish_edit(self._choices, selected)
            else:
                await self._save_edit(self._on_save(selected, self.editor.text), selected=selected)

    async def _save_edit(
        self, save: Awaitable[tuple[Choice, ...] | None], *, selected: str
    ) -> None:
        revision, editor, text = self.page_revision, self.editor, self.editor.text
        choices = await save
        if choices is None or revision != self.page_revision or not self._accepts_choice_updates():
            return
        if self.editor is editor and text == self.editor.text:
            self._finish_edit(choices, selected)
            return
        self.update_choices(choices, preferred_value=self._selected_value())
        if selected == self._editing_value and selected in self._list.filtered:
            row = self._list.filtered[selected]
            self._original = row.edit_value if row.edit_value is not None else row.label
        self._render_editor()

    def _finish_edit(self, choices: tuple[Choice, ...], selected: str) -> None:
        self._stop_edit_cursor()
        self._editing_value = self._list.editing = None
        self.credential = None
        self.editor = InlineEditor("", 1)
        self._original = ""
        search = self.query_one(Input)
        search.disabled = False
        if search.value and any(
            c.value == selected and not matches_filter(c, search.value.casefold().strip())
            for c in choices
        ):
            with self.prevent(Input.Changed):
                search.value = ""
        self._show_hint()
        self.update_choices(choices, preferred_value=selected)
        self._list.redraw(selected, self.progress)
        self._focus_menu()

    async def action_cancel(self) -> None:
        if self._editing_value is None:
            await super().action_cancel()
        else:
            self._finish_edit(self._choices, self._editing_value)

    async def action_switch_domain(self) -> None:
        if self.credential:
            self.editor = InlineEditor(self.credential.switch(self.editor.text), 1)
            self._reset_edit_cursor()
        else:
            await super().action_switch_domain()

    def on_key(self, event: events.Key) -> None:
        if self._editing_value is None or not event.is_printable or event.character is None:
            return
        event.stop()
        event.prevent_default()
        self._insert_text(event.character)

    def on_paste(self, event: events.Paste) -> None:
        if self._editing_value is None:
            return
        event.stop()
        event.prevent_default()
        self._insert_paste(event.text)

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button != 3 or self._editing_value is None:
            return
        event.prevent_default()
        event.stop()
        self._paste_system_clipboard()

    @work(group="editable-choice-clipboard")
    async def _paste_system_clipboard(self) -> None:
        try:
            value = await asyncio.to_thread(read_system_clipboard)
        except ClipboardReadError as exc:
            self.notify(str(exc), severity="warning", markup=False)
            return
        if self._editing_value is not None:
            self._insert_paste(value)

    def _insert_paste(self, value: str) -> None:
        self._insert_text(
            " ".join(value.splitlines())
            if self.editor.lines == 1
            else value.replace("\r\n", "\n").replace("\r", "\n")
        )

    def _insert_text(self, value: str) -> None:
        self.editor.replace(self.editor.cursor, self.editor.cursor, value)
        self._reset_edit_cursor()

    def _move(self, direction: int, *, horizontal: bool = False) -> None:
        if self._editing_value is None:
            if horizontal:
                self._move_group(direction)
            else:
                self._list.move(direction)
            return
        if horizontal:
            self.editor.cursor = max(0, min(len(self.editor.text), self.editor.cursor + direction))
        elif self.editor.lines > 1:
            self.editor.move_line(direction, self._editor_width())
        self._reset_edit_cursor()

    def action_previous_choice(self) -> None:
        self._move(-1)

    def action_next_choice(self) -> None:
        self._move(1)

    def action_previous_group(self) -> None:
        self._move(-1, horizontal=True)

    def action_next_group(self) -> None:
        self._move(1, horizontal=True)

    def action_edit(self, command: str) -> None:
        self.editor.edit(command)
        self._reset_edit_cursor()

    def _stop_edit_cursor(self) -> None:
        if self._edit_cursor_timer is not None:
            self._edit_cursor_timer.stop()
            self._edit_cursor_timer = None
        self.editor.blink = True

    def _reset_edit_cursor(self) -> None:
        self.editor.blink = True
        if self._edit_cursor_timer is not None:
            self._edit_cursor_timer.reset()
        self._render_editor()

    def _toggle_edit_cursor(self) -> None:
        if self._editing_value is None:
            self._stop_edit_cursor()
            return
        self.editor.blink = not self.editor.blink
        self._render_editor()

    def _editor_width(self) -> int:
        width = (
            self._list.scrollable_content_region.width
            - self._list.get_component_styles("option-list--option").padding.width
        )
        return max(1, width - (len(self.credential.marker) + 2 if self.credential else 0))

    def _render_editor(self) -> None:
        if self._editing_value is None or self._editing_value not in self._list.filtered:
            return
        row = self._list.filtered[self._editing_value]
        placeholder = row.edit_placeholder
        if self.credential:
            prefix = "Enter key" if self.credential.source == "inline" else "env:VARIABLE"
            placeholder = f"{prefix} — {placeholder}"
        self._list.paint(
            row.value,
            self.editor.prompt(
                theme_for(self),
                self._editor_width(),
                placeholder,
                self.credential.marker if self.credential else "",
                self.credential is not None or row.masked,
            ),
        )


@dataclass(frozen=True, slots=True)
class Confirmation:
    label: str = "Confirm"
    prompt: str | Callable[[tuple[str, ...]], Awaitable[str]] = ""


_CONFIRM = Confirmation()


class MultiChoiceScreen(ChoiceScreen):
    """Keep a filtered selection set while Enter confirms one or many choices."""

    DEFAULT_HINT = DEFAULT_TUI_THEME.inline_separator.join(
        ("↑/↓ move", "←/→ group", "Space toggle", "Ctrl+A all", "Enter confirm", "Esc close")
    )
    BACK_HINT = DEFAULT_TUI_THEME.inline_separator.join(
        ("↑/↓ move", "←/→ group", "Space toggle", "Ctrl+A all", "Enter confirm", "Esc back")
    )
    CONFIRM_HINT = DEFAULT_TUI_THEME.inline_separator.join(
        ("↑/↓ move", "Enter select", "Esc cancel")
    )

    BINDINGS = [
        Binding("space", "toggle_choice", "Toggle", show=False, priority=True),
        Binding("ctrl+a", "toggle_all", "Select / clear all", show=False, priority=True),
    ]

    def __init__(
        self,
        *,
        title: str,
        placeholder: str | None,
        choices: tuple[Choice, ...],
        on_confirm: MultiChoiceConfirmationHandler,
        confirmation: Confirmation = _CONFIRM,
        selected_values: tuple[str, ...] = (),
        interaction_hint: str | None = None,
        on_tab: ChoiceTabHandler | None = None,
    ) -> None:
        super().__init__(
            title=title,
            placeholder=placeholder,
            choices=choices,
            interaction_hint=interaction_hint,
            on_tab=on_tab,
        )
        self._on_confirm = on_confirm
        self._selected = set(selected_values).intersection(choice.value for choice in choices)
        self._confirm_label = confirmation.label
        self._destructive_prompt = confirmation.prompt
        self._confirmation_values: tuple[str, ...] = ()
        self._list.mark = self._marked

    def replace_catalog(
        self,
        *,
        title: str,
        choices: tuple[Choice, ...],
        confirm_label: str,
        interaction_hint: str | None = None,
    ) -> None:
        """Switch selectable catalogs without carrying selections across them."""

        self._selected.clear()
        self._confirmation_values = ()
        self._confirm_label = confirm_label
        self.replace_page(
            title=title,
            placeholder=self._placeholder,
            choices=choices,
            on_tab=self._on_tab,
            interaction_hint=interaction_hint,
        )

    def _filter_input(self) -> Input:
        return SelectionFilter(
            placeholder=self._placeholder or "", id="choice-filter", select_on_focus=False
        )

    def action_toggle_choice(self) -> None:
        if not self._confirmation_values and (key := self._selected_value()) is not None:
            self._selected.symmetric_difference_update({key})
            self._list.filtered[key] = self._marked(self._list.filtered[key])
            self._list.redraw(key, self.progress)

    def action_toggle_all(self) -> None:
        if self._confirmation_values:
            return
        visible = {key for key, c in self._list.filtered.items() if not c.disabled}
        if visible <= self._selected:
            self._selected.difference_update(visible)
        else:
            self._selected.update(visible)
        self.update_choices(self._choices, preferred_value=self._selected_value())

    async def _select_choice(self, selected: str) -> None:
        revision = self.page_revision
        if self._confirmation_values:
            changes = (
                await self._on_confirm(self._confirmation_values)
                if selected == "__multi_confirm__"
                else None
            )
            if self.page_revision == revision and self._accepts_choice_updates():
                self._confirmation_values = ()
                if changes is not None:
                    self._selected.intersection_update(c.value for c in changes)
                self.pop_page(choices=changes)
            return
        values = tuple(c.value for c in self._choices if c.value in self._selected) or (selected,)
        prompt = self._destructive_prompt
        if callable(prompt):
            try:
                prompt = await prompt(values)
            except Exception as exc:
                self.notify(str(exc), severity="error", markup=False)
                return
        if self.page_revision != revision or not self._accepts_choice_updates():
            return
        self._confirmation_values = values
        self.push_page(
            title=f"CONFIRM {self._title}",
            placeholder=None,
            interaction_hint=self.CONFIRM_HINT,
            choices=(
                Choice("__multi_cancel__", "Cancel"),
                Choice(
                    "__multi_confirm__",
                    f"{self._confirm_label} selected ({len(values)})",
                    description=prompt,
                    destructive=bool(self._destructive_prompt),
                ),
            ),
        )

    async def action_cancel(self) -> None:
        self._confirmation_values = ()
        await super().action_cancel()

    def _marked(self, choice: Choice) -> Choice:
        if self._confirmation_values:
            return choice
        theme = theme_for(self)
        marker = (
            theme.selected_choice_marker
            if choice.value in self._selected
            else theme.unselected_choice_marker
        )
        return (
            choice
            if marker == choice.selection_marker
            else replace(choice, selection_marker=marker)
        )


class ConfirmationScreen(ChoiceScreen):
    """Present a destructive confirmation with the shared menu chrome."""

    DEFAULT_HINT = DEFAULT_TUI_THEME.inline_separator.join(
        ("↑/↓ move", "Enter select", "Esc cancel")
    )
    BACK_HINT = DEFAULT_HINT
    CONFIRM_VALUE = "__confirmation_confirm__"

    def __init__(self, *, title: str, message: str, confirm_label: str = "Confirm") -> None:
        super().__init__(
            title=f"CONFIRM {title}",
            placeholder=None,
            choices=(
                Choice("__confirmation_cancel__", "Cancel"),
                Choice(self.CONFIRM_VALUE, confirm_label, description=message, destructive=True),
            ),
            initial_value="__confirmation_cancel__",
        )

    @classmethod
    async def ask(
        cls, menu: ChoiceScreen[Any], title: str, message: str, confirm_label: str = "Confirm"
    ) -> bool:
        screen = cls(title=title, message=message, confirm_label=confirm_label)
        return await menu.open_child(screen) == cls.CONFIRM_VALUE
