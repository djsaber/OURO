from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path

from ouro.skills.models import (
    LoadedSkill,
    SkillCatalog,
    SkillDiagnostic,
    SkillMetadata,
    SkillOrigin,
    SkillSource,
    select_skill,
)
from ouro.skills.parser import read_skill_metadata
from ouro.skills.storage import is_skill_workspace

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
        max_depth: int = 6,
        max_directories: int = 2000,
    ) -> None:
        self.root = Path(root).expanduser().resolve()
        self.default_source = default_source
        self.default_origin = default_origin
        self.max_depth = max(0, max_depth)
        self.max_directories = max(1, max_directories)

    def load_catalog(self) -> SkillCatalog:
        return load_skill_catalog((self,))

    def load_metadata(self) -> list[SkillMetadata]:
        return self.load_catalog().skills

    def load_content(self, skill_name: str) -> LoadedSkill:
        metadata = select_skill(self.load_metadata(), skill_name)
        if metadata is None:
            raise KeyError(f"unknown skill: {skill_name}")
        return load_skill_from_metadata(metadata)

    def document_paths(
        self, *, include_directory: Callable[[Path], bool] | None = None
    ) -> tuple[list[Path], list[SkillDiagnostic]]:
        if not self.root.is_dir():
            return [], []
        if any(is_skill_workspace(path) for path in (self.root, *self.root.parents)):
            return [], []
        direct = self.root / "SKILL.md"
        if direct.is_file():
            return [direct], []

        found: list[Path] = []
        diagnostics: list[SkillDiagnostic] = []
        stack: list[tuple[Path, int]] = [(self.root, 0)]
        visited: set[Path] = set()
        while stack:
            directory, depth = stack.pop()
            try:
                canonical = directory.resolve()
            except OSError:
                canonical = directory
            if canonical in visited:
                continue
            visited.add(canonical)
            if len(visited) > self.max_directories:
                diagnostics.append(
                    SkillDiagnostic(
                        code="scan_limit_reached",
                        message=f"stopped after scanning {self.max_directories} directories",
                        path=str(self.root),
                    )
                )
                break
            try:
                children = sorted(directory.iterdir(), key=lambda item: item.name.casefold())
            except OSError as exc:
                diagnostics.append(
                    SkillDiagnostic(
                        code="scan_failed",
                        message=str(exc),
                        path=str(directory),
                    )
                )
                continue
            if is_skill_workspace(directory):
                continue
            next_directories: list[Path] = []
            for child in children:
                if (
                    child.name in IGNORED_SKILL_DIRECTORIES
                    or not child.info.is_dir()
                    or (include_directory is not None and not include_directory(child))
                    or is_skill_workspace(child)
                ):
                    continue
                manifest = child / "SKILL.md"
                if manifest.is_file():
                    found.append(child.resolve() / manifest.name)
                elif depth < self.max_depth:
                    next_directories.append(child)
            stack.extend((child, depth + 1) for child in reversed(next_directories))
        return list(dict.fromkeys(found)), diagnostics


def load_skill_catalog(
    loaders: Iterable[SkillLoader], *, location: Path | None = None
) -> SkillCatalog:
    diagnostics: list[SkillDiagnostic] = []
    sources: dict[Path, SkillLoader] = {}
    for loader in loaders:
        documents, issues = loader.document_paths()
        diagnostics.extend(issues)
        for path in documents:
            if location is None or path == location:
                sources[path] = loader
    skills = []
    for location, loader in sources.items():
        entry = read_skill_metadata(
            location, source=loader.default_source, origin=loader.default_origin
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
