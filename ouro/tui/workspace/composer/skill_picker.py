"""Skill selection projected onto the shared composer reference menu."""

import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from ouro.serialization.input import InputSkillReference
from ouro.skills import SkillMetadata
from ouro.tui.terminal.theme import TuiTheme
from ouro.tui.workspace.composer.catalog import TuiCommandArgument


class SkillPicker:
    def __init__(self) -> None:
        self.options: dict[str, SkillMetadata] = {}
        self.selected: dict[str, None] = {}
        self.loading = True
        self._duplicate_names: set[str] = set()

    def load(
        self, skills: Sequence[SkillMetadata], existing: Sequence[InputSkillReference]
    ) -> None:
        selected = {ref.identity for ref in existing}
        names = Counter(skill.name for skill in skills)
        paths = Counter(Path(skill.location) for skill in skills)
        self._duplicate_names = {name for name, count in names.items() if count > 1}
        self.options = {
            json.dumps(asdict(skill.identity), ensure_ascii=False, separators=(",", ":")): skill
            for skill in skills
            if skill.identity not in selected
            and not (names[skill.name] == 1 and skill.name in selected)
            and not (paths[Path(skill.location)] == 1 and Path(skill.location) in selected)
        }
        self.loading = False

    def toggle(self, item: TuiCommandArgument) -> None:
        if item.value in self.selected:
            del self.selected[item.value]
        else:
            self.selected[item.value] = None

    def skills_for(self, current: TuiCommandArgument | None) -> tuple[InputSkillReference, ...]:
        keys = tuple(self.selected) or ((current.value,) if current else ())
        chosen = (self.options[key] for key in keys)
        return tuple(
            InputSkillReference(name=skill.name, package=skill.identity) for skill in chosen
        )

    def arguments(self, query: str, theme: TuiTheme) -> tuple[TuiCommandArgument, ...]:
        needle = query.casefold().strip()
        return tuple(
            TuiCommandArgument(
                key,
                f"{skill.identity.folder} · {skill.identity.scope}  "
                f"{skill.description}  {skill.location}"
                if skill.name in self._duplicate_names
                else skill.description,
                label=skill.name,
                checked=key in self.selected,
                accent=theme.accent if key in self.selected else None,
            )
            for key, skill in self.options.items()
            if needle in skill.name.casefold()
            or needle in skill.location.casefold()
            or needle in skill.identity.scope.casefold()
            or needle in skill.identity.folder.casefold()
        )
