from __future__ import annotations

from pathlib import Path

from ouro.skills.models import (
    LoadedSkill,
    SkillCatalog,
    SkillDiagnostic,
    SkillMetadata,
    SkillOrigin,
    SkillSource,
)
from ouro.skills.parser import SkillDocumentParser

_SKIP_DIRECTORIES = {
    ".git",
    ".hg",
    ".svn",
    ".tox",
    ".venv",
    "__pycache__",
    "node_modules",
}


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
        parser: SkillDocumentParser | None = None,
    ) -> None:
        self.root = Path(root).expanduser().resolve()
        self.default_source = default_source
        self.default_origin = default_origin
        self.max_depth = max(0, max_depth)
        self.max_directories = max(1, max_directories)
        self.parser = parser or SkillDocumentParser()
        self._diagnostics: list[SkillDiagnostic] = []

    @property
    def diagnostics(self) -> tuple[SkillDiagnostic, ...]:
        return tuple(self._diagnostics)

    def load_catalog(self) -> SkillCatalog:
        candidates: dict[str, list[SkillMetadata]] = {}
        self._diagnostics = []
        for location in self._skill_paths():
            result = self.parser.parse(
                location,
                source=self.default_source,
                origin=self.default_origin,
                metadata_only=True,
            )
            self._diagnostics.extend(result.diagnostics)
            if result.skill is not None:
                metadata = result.skill.metadata
                candidates.setdefault(metadata.name, []).append(metadata)

        discovered: list[SkillMetadata] = []
        for name, matches in sorted(candidates.items()):
            if len(matches) > 1:
                # Directory aliases follow the precedence of their canonical manifests.
                matches.sort(
                    key=lambda item: (len(Path(item.location).parts), item.location.casefold())
                )
            winner = matches[0]
            discovered.append(winner)
            for shadowed in matches[1:]:
                self._diagnostics.append(
                    SkillDiagnostic(
                        code="duplicate_name",
                        message=f"skill {name!r} at {shadowed.location} is shadowed by "
                        f"{winner.location} within the same root",
                        path=shadowed.location,
                    )
                )
        return SkillCatalog(skills=discovered, diagnostics=list(self._diagnostics))

    def load_metadata(self) -> list[SkillMetadata]:
        return self.load_catalog().skills

    def load_content(self, skill_name: str) -> LoadedSkill:
        metadata = self.load_catalog().by_name().get(skill_name)
        if metadata is None:
            raise KeyError(f"unknown skill: {skill_name}")
        return load_skill_from_metadata(metadata)

    def _skill_paths(self) -> list[Path]:
        if not self.root.is_dir():
            return []
        direct = self.root / "SKILL.md"
        if direct.is_file():
            return [direct]

        found: list[Path] = []
        stack: list[tuple[Path, int]] = [(self.root, 0)]
        visited: set[Path] = set()
        scanned = 0
        while stack:
            directory, depth = stack.pop()
            try:
                canonical = directory.resolve()
            except OSError:
                canonical = directory
            if canonical in visited:
                continue
            visited.add(canonical)
            scanned += 1
            if scanned > self.max_directories:
                self._diagnostics.append(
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
                self._diagnostics.append(
                    SkillDiagnostic(
                        code="scan_failed",
                        message=str(exc),
                        path=str(directory),
                    )
                )
                continue
            next_directories: list[Path] = []
            for child in children:
                if child.name in _SKIP_DIRECTORIES or not child.info.is_dir():
                    continue
                manifest = child / "SKILL.md"
                if manifest.is_file():
                    found.append(manifest)
                elif depth < self.max_depth:
                    next_directories.append(child)
            stack.extend((child, depth + 1) for child in reversed(next_directories))
        return found


def load_skill_from_metadata(
    metadata: SkillMetadata, *, include_resources: bool = True
) -> LoadedSkill:
    """Read the selected document as it exists now, preserving its catalog identity."""

    path = Path(metadata.location)
    return LoadedSkill(
        metadata=metadata.model_copy(deep=True),
        content=path.read_text(encoding="utf-8-sig"),
        resources=_resource_paths(path.parent) if include_resources else [],
    )


def _resource_paths(skill_dir: Path) -> list[str]:
    resources: list[str] = []
    for directory, subdirectories, filenames in skill_dir.walk():
        subdirectories[:] = [name for name in subdirectories if name not in _SKIP_DIRECTORIES]
        for name in filenames:
            if name == "SKILL.md" or name in _SKIP_DIRECTORIES:
                continue
            path = directory / name
            if path.is_file():
                resources.append(path.relative_to(skill_dir).as_posix())
    return sorted(resources, key=str.casefold)
