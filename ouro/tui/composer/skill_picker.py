"""Skill selection projected onto the shared composer reference menu."""

from __future__ import annotations

from dataclasses import replace

from ouro.core.input_content import InputSkillReference
from ouro.tui.commands import TuiCommandArgument
from ouro.tui.theme import TuiTheme


class SkillPicker:
    def __init__(self, options: tuple[TuiCommandArgument, ...]) -> None:
        self.options = options
        self.selected: dict[str, TuiCommandArgument] = {}
        self.loading = False

    def toggle(self, item: TuiCommandArgument) -> None:
        if item.value in self.selected:
            del self.selected[item.value]
        else:
            self.selected[item.value] = item

    def skills_for(self, current: TuiCommandArgument | None) -> tuple[InputSkillReference, ...]:
        items = tuple(self.selected.values()) or ((current,) if current else ())
        return tuple(
            InputSkillReference(name=item.display_label, location=item.value) for item in items
        )

    def arguments(self, query: str, theme: TuiTheme) -> tuple[TuiCommandArgument, ...]:
        needle = query.casefold().strip()
        return tuple(
            replace(
                item,
                checked=item.value in self.selected,
                accent=theme.accent if item.value in self.selected else None,
            )
            for item in self.options
            if needle in item.display_label.casefold() or needle in item.value.casefold()
        )
