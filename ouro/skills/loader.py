from __future__ import annotations

import stat
from collections.abc import Iterable
from pathlib import Path

from ouro.kernel.skill import SkillPackageId
from ouro.skills.models import (
    LoadedSkill,
    SkillCatalog,
    SkillDiagnostic,
    SkillMetadata,
    SkillOrigin,
    SkillPackage,
    SkillSource,
    directory_scope,
)
from ouro.skills.parser import read_skill_metadata

IGNORED_SKILL_DIRECTORIES = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".tox",
        ".venv",
        "__pycache__",
        "node_modules",
    }
)


class SkillLoader:
    """Discover and activate standard Agent Skills below one configured root."""

    def __init__(
        self,
        root: str | Path,
        *,
        default_source: SkillSource = "user",
        default_origin: SkillOrigin = "configured",
        scope: str | None = None,
        resolved: bool = False,
    ) -> None:
        self.root = Path(root) if resolved else Path(root).expanduser().resolve()
        self.default_source = default_source
        self.default_origin = default_origin
        self.scope = scope or directory_scope(self.root, default_source, default_origin)

    def load_catalog(self) -> SkillCatalog:
        return load_skill_catalog((self,))

    def load_metadata(self) -> list[SkillMetadata]:
        return self.load_catalog().skills

    def document_paths(self) -> tuple[list[Path], list[SkillDiagnostic]]:
        try:
            children = list(self.root.iterdir())
        except FileNotFoundError:
            return [], []
        except OSError as exc:
            return [], [
                SkillDiagnostic(
                    scope=self.scope, code="scan_failed", message=str(exc), path=str(self.root)
                )
            ]
        found = []
        issues = []
        for child in sorted(children, key=lambda item: item.name):
            if not child.info.is_dir():
                continue
            document = child / "SKILL.md"
            try:
                if not stat.S_ISREG(document.stat().st_mode):
                    raise OSError("SKILL.md must be a regular file")
            except FileNotFoundError, NotADirectoryError:
                continue
            except OSError as exc:
                issues.append(
                    SkillDiagnostic(
                        scope=self.scope,
                        folder=SkillPackageId(scope=self.scope, folder=child.name).folder,
                        code="read_failed",
                        message=str(exc),
                        path=str(document),
                    )
                )
                continue
            found.append(document)
        return found, issues


def load_skill_catalog(
    loaders: Iterable[SkillLoader],
    *,
    packages: Iterable[SkillPackage] = (),
    location: Path | None = None,
    folder: str | None = None,
) -> SkillCatalog:
    diagnostics: list[SkillDiagnostic] = []
    declared = list(packages)
    for loader in loaders:
        documents, issues = loader.document_paths()
        diagnostics.extend(
            issue
            for issue in issues
            if (
                location is None
                or location in (loader.root, Path(issue.path))
                or (issue.code == "scan_failed" and location.parent.parent == loader.root)
            )
            and (folder is None or issue.code == "scan_failed" or issue.folder == folder)
        )
        declared.extend(
            SkillPackage(path.parent, loader.scope, loader.default_source, loader.default_origin)
            for path in documents
        )
    candidates: dict[SkillPackageId, dict[Path, SkillPackage]] = {}
    for package in declared:
        directory = package.directory.absolute()
        identity = SkillPackageId(scope=package.scope, folder=package.folder or directory.name)
        candidates.setdefault(identity, {}).setdefault(directory / "SKILL.md", package)
    skills = []
    for identity, declarations in candidates.items():
        if folder is not None and identity.folder != folder:
            continue
        if (
            location is not None
            and location not in declarations
            and all(path.parent.parent != location for path in declarations)
        ):
            continue
        if len(declarations) > 1:
            paths = sorted(map(str, declarations))
            diagnostics.append(
                SkillDiagnostic(
                    level="error",
                    code="conflicting_package",
                    scope=identity.scope,
                    folder=identity.folder,
                    path=paths[0],
                    message=(
                        f"{identity.scope}/{identity.folder} has conflicting locations: "
                        + ", ".join(paths)
                    ),
                )
            )
            continue
        path, package = next(iter(declarations.items()))
        entry = read_skill_metadata(
            path,
            source=package.source,
            origin=package.origin,
            identity=identity,
            plugin=package.plugin,
        )
        if isinstance(entry, SkillDiagnostic):
            diagnostics.append(entry)
        else:
            skills.append(entry)
    return SkillCatalog(
        skills=sorted(skills, key=lambda item: (item.name, item.location)), diagnostics=diagnostics
    )


def read_skill_document(metadata: SkillMetadata) -> str:
    return Path(metadata.location).read_text(encoding="utf-8-sig")


def read_skill_activation(metadata: SkillMetadata) -> tuple[str, str]:
    """Read the name and instructions from one version of the selected document."""
    document = read_skill_document(metadata)
    entry = read_skill_metadata(
        Path(metadata.location), identity=metadata.identity, document=document
    )
    if isinstance(entry, SkillDiagnostic):
        raise ValueError(f"{entry.path}: {entry.message}")
    return entry.name, document


def load_skill_from_metadata(metadata: SkillMetadata) -> LoadedSkill:
    """Read the document and list its resources for an explicit details query."""

    path = Path(metadata.location)
    return LoadedSkill(
        metadata=metadata,
        content=read_skill_document(metadata),
        resources=_resource_paths(path.parent),
    )


def _resource_paths(skill_dir: Path) -> list[str]:
    resources: list[str] = []
    for directory, subdirectories, filenames in skill_dir.walk():
        subdirectories[:] = [
            name for name in subdirectories if name not in IGNORED_SKILL_DIRECTORIES
        ]
        for name in filenames:
            if name == "SKILL.md" or name in IGNORED_SKILL_DIRECTORIES:
                continue
            path = directory / name
            if path.is_file():
                resources.append(path.relative_to(skill_dir).as_posix())
    return sorted(resources, key=str.casefold)
