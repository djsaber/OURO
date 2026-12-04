from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import Field

from ouro.core.base import OuroModel
from ouro.core.errors import SkillManagementError

SkillSource = Literal["user", "workspace", "plugin"]
SkillOrigin = Literal[
    "ouro",
    "agents",
    "claude",
    "copilot",
    "codex",
    "github",
    "configured",
    "plugin",
]
DiagnosticLevel = Literal["warning", "error"]


class SkillDiagnostic(OuroModel):
    level: DiagnosticLevel = "warning"
    code: str
    message: str
    path: str


class SkillMetadata(OuroModel):
    """Catalog metadata parsed from a standard Agent Skills ``SKILL.md`` file."""

    name: str
    description: str
    location: str
    source: SkillSource = "user"
    origin: SkillOrigin = "configured"
    enabled: bool = True
    license: str | None = None
    compatibility: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    allowed_tools: str | None = None
    user_invocable: bool = True
    disable_model_invocation: bool = False
    argument_hint: str | None = None
    extensions: dict[str, Any] = Field(default_factory=dict)

    @property
    def user_invocation_error(self) -> Literal["disabled_skill", "not_user_invocable"] | None:
        if not self.enabled:
            return "disabled_skill"
        return None if self.user_invocable else "not_user_invocable"


class LoadedSkill(OuroModel):
    metadata: SkillMetadata
    content: str
    resources: list[str] = Field(default_factory=list)


class SkillCatalog(OuroModel):
    skills: list[SkillMetadata] = Field(default_factory=list)
    diagnostics: list[SkillDiagnostic] = Field(default_factory=list)


class _LocatedSkill(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def location(self) -> str: ...


def skills_by_location(skills: Iterable[SkillMetadata]) -> dict[Path, SkillMetadata]:
    return {Path(skill.location): skill for skill in skills}


def capture_skills(skills: Iterable[SkillMetadata]) -> tuple[SkillMetadata, ...]:
    return tuple(skill.model_copy(deep=True) for skill in skills_by_location(skills).values())


def skill_locations(skills: Iterable[_LocatedSkill], *, relative_to: Path | None = None) -> str:
    paths = (Path(skill.location) for skill in skills)
    return ", ".join(
        path.relative_to(relative_to).as_posix()
        if relative_to is not None and path.is_relative_to(relative_to)
        else str(path)
        for path in paths
    )


def skill_document_path(selector: str | Path, *, relative_to: Path | None = None) -> Path | None:
    path = Path(selector)
    if not path.match("SKILL.md"):
        return None
    path = path.expanduser().with_name("SKILL.md")
    return relative_to / path if relative_to is not None else path


def select_skill[T: _LocatedSkill](skills: Iterable[T], selector: str) -> T | None:
    """Select a catalog location, or a display name when it identifies one package."""
    path = skill_document_path(selector)
    if path is not None:
        path = path.parent.resolve() / path.name
        return next((skill for skill in skills if Path(skill.location) == path), None)
    return select_skill_by_name(skills, selector)


def select_skill_by_name[T: _LocatedSkill](
    skills: Iterable[T], name: str, *, relative_to: Path | None = None
) -> T | None:
    matches = [skill for skill in skills if skill.name == name]
    if len(matches) > 1:
        locations = skill_locations(matches, relative_to=relative_to)
        raise SkillManagementError(f"ambiguous skill {name!r}; choose a SKILL.md: {locations}")
    return matches[0] if matches else None
