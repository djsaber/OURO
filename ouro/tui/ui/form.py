"""Declarative fields and draft submission on a persistent menu panel."""

import json
import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, cast

from ouro.tui.terminal.theme import theme_for
from ouro.tui.ui.editors import EditableChoiceScreen
from ouro.tui.ui.menu_parts import Choice


@dataclass(frozen=True, slots=True)
class FieldSpec:
    key: str
    label: str
    group: str = ""
    kind: Literal["text", "masked", "toggle", "select", "json"] = "text"
    options: tuple[str, ...] = ()
    placeholder: str = ""
    description: str = ""
    visible_when: Callable[[FormScreen[Any]], bool] | None = None
    trailing: str | None = None
    empty: str = ""
    lines: int = 1
    disabled: bool = False
    enabled: bool | None = None
    warning: bool = False
    badge: str = ""
    badges: tuple[str, str] | None = None
    number: Literal["integer", "float"] | None = None

    def row(self, form: FormScreen[Any]) -> Choice:
        value = form.values.get(self.key, "")
        trailing = self.trailing
        state = self.enabled
        edit = None
        if self.kind == "toggle":
            state = form.toggles.get(self.key, False)
        else:
            if self.kind != "select":
                edit = value
            if trailing is None:
                trailing = value or self.empty
                if self.kind == "masked" and value:
                    trailing = theme_for(form).mask_character * 5
        return Choice(
            self.key,
            self.label,
            self.description,
            group=self.group,
            trailing=trailing or "",
            edit_value=edit,
            edit_placeholder=self.placeholder,
            edit_lines=self.lines,
            masked=self.kind == "masked",
            trailing_badge=self.badges[int(bool(state))] if self.badges else self.badge,
            enabled_state=state if not self.badges else None,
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
    """Keep edits local until Save. Escape cancels the active edit before closing the draft."""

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
            self.toggles[selected] = not self.toggles.get(selected, False)
        elif spec.kind == "select":
            current = self.values.get(selected)
            options = spec.options
            index = options.index(current) + 1 if current in options else 0
            self.values[selected] = options[index % len(options)]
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
