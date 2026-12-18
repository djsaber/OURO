"""The stable identity of an installed skill package."""

import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET


@dataclass(frozen=True, slots=True)
class SkillPackageId:
    scope: str
    folder: str

    def __post_init__(self) -> None:
        if (
            not self.scope
            or not self.folder
            or self.folder in (".", "..")
            or Path(self.folder).name != self.folder
        ):
            raise ValueError("expected a source scope and a package folder name")
        object.__setattr__(self, "folder", os.path.normcase(self.folder))


AGENT_SKILLS_PROMPT_TEMPLATE = """
## Agent Skills

<skills-instructions>
Use skills relevant to the request. If the instructions are already supplied, use them directly.
Otherwise read the selected SKILL.md at its listed path. Resolve references and scripts relative
to its directory as needed.
</skills-instructions>

<available-skills>
{{ skills }}
</available-skills>
"""


def render_agent_skills_prompt(skills: Sequence[Any]) -> str:
    """Render the available entries supplied by the skill catalog."""
    if not skills:
        return ""
    available_lines: list[str] = []
    for skill in skills:
        entry = ET.Element("skill", name=str(skill.name), path=str(skill.location))
        entry.text = " ".join(skill.description.splitlines())
        available_lines.append(ET.tostring(entry, encoding="unicode"))
    return AGENT_SKILLS_PROMPT_TEMPLATE.replace("{{ skills }}", "\n".join(available_lines))
