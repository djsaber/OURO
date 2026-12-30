"""Skill selection projected onto the shared composer reference menu."""

import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from ouro.config.views import SkillView
from ouro.serialization.input import InputSkillReference
from ouro.tui.terminal.theme import TuiTheme
from ouro.tui.workspace.composer.catalog import TuiCommandArgument

from .reference_picker import ReferencePicker


class SkillPicker(ReferencePicker[str]):
    command = "@skill"
    title = "skills"
    heading = "Skills"

    def __init__(self, existing: int = 0) -> None:
        super().__init__(existing)
        self.options: dict[str, SkillView] = {}
        self._duplicate_names: set[str] = set()

    def load(self, skills: Sequence[SkillView], existing: Sequence[InputSkillReference]) -> None:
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

    def key(self, value: str) -> str | None:
        return value if value in self.options else None

    def references(self, current: TuiCommandArgument | None) -> tuple[InputSkillReference, ...]:
        keys = self.chosen(current)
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
