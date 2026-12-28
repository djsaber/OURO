"""Declarative fields and draft submission on a persistent menu panel."""

import json
import math
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, cast

from textual import events, on
from textual.widgets import OptionList, Static

from ouro.tui.terminal.theme import label_text, theme_for
from ouro.tui.ui.editors import EditableChoiceScreen
from ouro.tui.ui.menu import ChoiceScreen
from ouro.tui.ui.menu_parts import Choice, toggle_label


@dataclass(frozen=True, slots=True)
class FieldSpec:
    key: str
    label: str
    group: str = ""
    kind: Literal["text", "masked", "toggle", "select", "json"] = "text"
    options: tuple[Choice, ...] = ()
    placeholder: str = ""
    description: str = ""
    group_trailing: str = ""
    visible_when: Callable[[FormScreen[Any]], bool] | None = None
    trailing: str | None = None
    empty: str = ""
    lines: int = 1
    disabled: bool = False
    warning: bool = False
    badge: str = ""
    number: Literal["integer", "float"] | None = None
    on_toggle: Callable[[bool], Awaitable[object]] | None = None

    def row(self, form: FormScreen[Any]) -> Choice:
        value = form.values.get(self.key, "")
        trailing = self.trailing
        state = None
        edit = None
        if self.kind == "toggle":
            state = form.toggles.get(self.key, False)
            trailing = toggle_label(state)
        else:
            if self.kind != "select":
                edit = value
            elif trailing is None:
                trailing = next((c.label for c in self.options if c.value == value), None)
            if trailing is None:
                trailing = value or self.empty
                if self.kind == "masked" and value:
                    trailing = theme_for(form).mask_character * 5
        return Choice(
            self.key,
            self.label,
            self.description,
            group=self.group,
            group_trailing=self.group_trailing,
            trailing=trailing or "",
            edit_value=edit,
            edit_placeholder=self.placeholder,
            edit_lines=self.lines,
            masked=self.kind == "masked",
            trailing_badge=self.badge,
            enabled_state=state,
            disabled=self.disabled,
            description_accent=theme_for(form).danger if self.warning else None,
        )


@dataclass(frozen=True, slots=True)
class SaveAction:
    key: str = "save"
    label: str = "Save"
    hint: str = ""
    error_detail: bool = False


_SAVE = SaveAction()


class FormScreen[DraftT = object](EditableChoiceScreen[DraftT]):
    """Stage form edits until Save, except for settings with their own write operation."""

    DEFAULT_HINT = ChoiceScreen.DEFAULT_HINT
    BACK_HINT = ChoiceScreen.BACK_HINT

    def __init__(
        self,
        *,
        title: str,
        fields: tuple[FieldSpec, ...] = (),
        values: dict[str, str] | None = None,
        toggles: dict[str, bool] | None = None,
        placeholder: str | None = None,
        save: SaveAction | None = _SAVE,
        strip: bool = True,
        interaction_hint: str | None = None,
    ) -> None:
        self.values = dict(values or {})
        self.toggles = dict(toggles or {})
        self._saved_values = self.values.copy()
        self._saved_toggles = self.toggles.copy()
        self._unsaved = False
        self._specs = fields
        self._save = save
        self._strip = strip
        self._fields: dict[str, FieldSpec] = {}
        super().__init__(
            title=title,
            placeholder=placeholder,
            choices=self.rows(),
            on_save=self._save_field,
            interaction_hint=interaction_hint,
        )

    def has_unsaved_changes(self) -> bool:
        return self._save is not None and (
            any(value != self._saved_values.get(key, "") for key, value in self.values.items())
            or any(
                value != self._saved_toggles.get(key, False) for key, value in self.toggles.items()
            )
        )

    def _update_title(self) -> None:
        unsaved = self.has_unsaved_changes() or (
            self._editing_value is not None and self.editor.text != self._original
        )
        if unsaved != self._unsaved:
            self._unsaved = unsaved
            self._render_form_title()

    def _render_form_title(self) -> None:
        widget = self.query_one("#choice-title", Static)
        theme = theme_for(self)
        title = label_text(self.page_title, theme=theme)
        if self._unsaved:
            marker = label_text(f"{theme.inline_separator}Unsaved", theme=theme)
            title.truncate(max(0, widget.size.width - marker.cell_len), overflow="ellipsis")
            title.append(marker)
        widget.update(title)

    def on_resize(self, event: events.Resize) -> None:
        if self._unsaved:
            self.call_after_refresh(self._render_form_title)

    def _render_hint(self) -> None:
        self._update_title()
        super()._render_hint()

    def _reset_edit_cursor(self) -> None:
        super()._reset_edit_cursor()
        self._update_title()

    def fields(self) -> Iterable[FieldSpec | Choice]:
        return self._specs

    def rows(self) -> tuple[Choice, ...]:
        self._fields.clear()
        rows = []
        for spec in self.fields():
            if isinstance(spec, Choice):
                rows.append(spec)
                continue
            if spec.visible_when and not spec.visible_when(self):
                continue
            self._fields[spec.key] = spec
            rows.append(spec.row(self))
        if self._save:
            try:
                self.draft()
                error = ""
            except (ValueError, KeyError) as exc:
                error = self.error_message(exc)
            rows.append(
                Choice(
                    self._save.key,
                    self._save.label,
                    group="ACTIONS",
                    trailing="" if self._save.error_detail else error or self._save.hint,
                    description=error if self._save.error_detail else "",
                    disabled=bool(error),
                )
            )
        return tuple(rows)

    def draft(self) -> DraftT:
        result: dict[str, object] = {}
        for key, field in self._fields.items():
            if field.on_toggle is not None:
                continue
            value = self.values.get(key, "")
            if field.kind == "toggle":
                result[key] = self.toggles.get(key, False)
            elif field.kind == "json":
                result[key] = json_value(value, field.label)
            elif field.number == "integer":
                result[key] = integer(value, field.label)
            elif field.number == "float":
                result[key] = number(value, field.label)
            else:
                result[key] = value
        return cast(DraftT, result)

    def error_message(self, error: Exception) -> str:
        return str(error)

    async def activate(self, key: str) -> None:
        """Handle a custom action or a selection with its own picker."""

    @on(OptionList.OptionSelected)
    async def _autosave_choice(self, event: OptionList.OptionSelected) -> None:
        # Serialize local writes on the screen's message queue. The default
        # selection worker is cancelled when another row is selected.
        spec = self._fields.get(event.option.id or "")
        if spec is not None and spec.on_toggle is not None and self._editing_value is None:
            event.stop()
            event.prevent_default()
            await self._select_choice(spec.key)

    async def _select_choice(self, selected: str) -> None:
        if self._editing_value is not None:
            await super()._select_choice(selected)
            return
        if self._save and selected == self._save.key:
            try:
                result = self.draft()
            except (ValueError, KeyError) as exc:
                self._show_hint(self.error_message(exc))
                return
            self.dismiss(result)
            return
        spec = self._fields.get(selected)
        if spec is None or spec.kind == "select" and not spec.options:
            await self.activate(selected)
        elif spec.kind == "toggle":
            enabled = not self.toggles.get(selected, False)
            if spec.on_toggle is not None:
                try:
                    await spec.on_toggle(enabled)
                except Exception as exc:
                    self.notify(
                        str(exc),
                        title=f"Could not save {spec.label}",
                        severity="error",
                        markup=False,
                    )
                    return
                self._saved_toggles[selected] = enabled
            self.toggles[selected] = enabled
        elif spec.kind == "select":
            value = await self.pick(
                spec.label.upper(), spec.options, initial_value=self.values.get(selected)
            )
            if value is not None:
                self.values[selected] = value
        else:
            await super()._select_choice(selected)
            return
        if self._accepts_choice_updates():
            self.refresh_fields(selected)

    def refresh_fields(self, key: str) -> None:
        self.update_choices(self.rows(), preferred_value=key)
        self._list.focus()

    async def _save_field(self, field_id: str, value: str) -> tuple[Choice, ...] | None:
        self.values[field_id] = value.strip() if self._strip else value
        return self.rows()


def json_value(raw: str, label: str) -> object | None:
    normalized = raw.strip()
    if not normalized:
        return None
    try:
        return json.loads(normalized)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} must be valid JSON: {exc.msg}") from exc


def json_text(value: Mapping[str, object]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def json_object(raw: str, label: str) -> dict[str, object]:
    normalized = raw.strip()
    if not normalized:
        return {}
    try:
        parsed = json.loads(normalized)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} must be valid JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{label} must be a JSON object")
    return parsed


def json_summary(raw: str, label: str = "Request options") -> str:
    try:
        value = json_object(raw, label)
    except ValueError:
        return "Invalid JSON"
    return "None" if not value else f"{len(value)} fields"


def positive_int(raw: str, label: str) -> int:
    value = integer(raw, label)
    if value < 1:
        raise ValueError(f"{label} must be positive")
    return value


def integer(raw: str, label: str) -> int:
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{label} must be an integer") from exc


def number(raw: str, label: str) -> float:
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{label} must be a number") from exc
    if not math.isfinite(value):
        raise ValueError(f"{label} must be finite")
    return value


def positive_float(raw: str, label: str) -> float:
    value = number(raw, label)
    if value <= 0:
        raise ValueError(f"{label} must be positive")
    return value
