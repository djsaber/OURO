from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import ConfigDict, Field

from ouro.kernel.ports.extensions import SkillPackage as ExtensionSkill
from ouro.kernel.skill import SkillPackageId
from ouro.serialization import OuroModel

SkillSource = Literal["user", "workspace", "plugin"]
SkillOrigin = Literal[
    "ouro",
    "agents",
    "claude",
    "codex",
    "configured",
    "plugin",
]
DiagnosticLevel = Literal["warning", "error"]


def directory_scope(
    root: Path, source: SkillSource, origin: SkillOrigin, workspace: Path | None = None
) -> str:
    parts = [f"{origin}.{source}"]
    paths = []
    if source == "workspace" and workspace is not None:
        paths.append(workspace)
    if origin == "configured":
        paths.append(root)
    for path in paths:
        parts.append(Path(os.path.normcase(str(path.absolute()))).as_uri())
    return "@".join(parts)


def package_identity(document: Path, scope: str | None = None) -> SkillPackageId:
    return SkillPackageId(
        scope=scope or directory_scope(document.parent.parent.resolve(), "user", "configured"),
        folder=document.parent.name,
    )


class SkillDiagnostic(OuroModel):
    scope: str
    folder: str | None = None
    level: DiagnosticLevel = "warning"
    code: str
    message: str
    path: str


class PluginSkillOwner(OuroModel):
    model_config = ConfigDict(frozen=True)

    plugin_id: str
    plugin_name: str


@dataclass(frozen=True)
class SkillPackage:
    directory: Path
    scope: str
    source: SkillSource = "user"
    origin: SkillOrigin = "configured"
    plugin: PluginSkillOwner | None = None
    folder: str | None = None


class SkillMetadata(OuroModel):
    """A selectable document and its Host-provided source."""

    model_config = ConfigDict(frozen=True)

    name: str
    description: str
    location: str
    source: SkillSource = "user"
    origin: SkillOrigin = "configured"
    enabled: bool = True
    plugin: PluginSkillOwner | None = None
    identity: SkillPackageId = Field(
        default_factory=lambda data: package_identity(Path(data["location"]))
    )


class LoadedSkill(OuroModel):
    metadata: SkillMetadata
    content: str
    resources: list[str] = Field(default_factory=list)


class SkillCatalog(OuroModel):
    skills: list[SkillMetadata] = Field(default_factory=list)
    diagnostics: list[SkillDiagnostic] = Field(default_factory=list)


def skill_document_path(selector: str | Path) -> Path | None:
    path = Path(selector)
    if not path.match("SKILL.md"):
        return None
    return path.expanduser().with_name("SKILL.md")


def resolve_package_directory(directory: Path) -> Path:
    """Normalize the parent while retaining the registered folder, including a directory link."""
    directory = directory.expanduser().absolute()
    parent = directory.parent.resolve()
    return parent.parent if directory.name == ".." else parent / directory.name


def available_skills(catalog: SkillCatalog) -> tuple[ExtensionSkill, ...]:
    return tuple(
        ExtensionSkill(s.name, s.description, s.location, s.plugin.plugin_id if s.plugin else None)
        for s in catalog.skills
        if s.enabled
    )
