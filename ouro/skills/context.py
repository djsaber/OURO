from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from ouro.config.skills import (
    SKILL_DISCOVERY_SOURCE_IDS,
    SkillConfig,
    SkillConfigManager,
)
from ouro.skills.loader import SkillLoader
from ouro.skills.models import (
    SkillCatalog,
    SkillDiagnostic,
    SkillMetadata,
    SkillOrigin,
    SkillSource,
)


@dataclass(frozen=True)
class SkillRoot:
    path: Path
    source: SkillSource
    origin: SkillOrigin = "configured"
    enabled: bool = True

    @property
    def source_id(self) -> str:
        return f"{self.origin}.{self.source}"


@dataclass(frozen=True)
class SkillDirectory:
    """The directory source bound to a local Host."""

    home: Path
    cwd: Path

    def __call__(self) -> tuple[SkillMetadata, ...]:
        return tuple(discover_skill_catalog(home=self.home, cwd=self.cwd).skills)

    def inspect(self, *, include_disabled: bool) -> DirectorySkillCatalog:
        config = SkillConfigManager(self.home).snapshot().config
        roots = default_skill_roots(home=self.home, cwd=self.cwd, config=config)
        return DirectorySkillCatalog(roots, config, _scan(roots, config, include_disabled))


@dataclass(frozen=True)
class DirectorySkillCatalog:
    roots: list[SkillRoot]
    config: SkillConfig
    catalog: SkillCatalog


def discover_skill_catalog(
    *,
    home: str | Path | None = None,
    cwd: str | Path | None = None,
    user_home: str | Path | None = None,
    include_disabled: bool = False,
) -> SkillCatalog:
    ouro_home = _ouro_home(home)
    config = SkillConfigManager(ouro_home).snapshot().config
    if not config.enabled:
        return SkillCatalog()
    roots = default_skill_roots(
        home=ouro_home,
        cwd=cwd,
        user_home=user_home,
        config=config,
    )
    return _scan(roots, config, include_disabled)


def _scan(roots: list[SkillRoot], config: SkillConfig, include_disabled: bool) -> SkillCatalog:
    return skill_catalog_from_roots(
        roots,
        disabled=config.disabled,
        include_disabled=include_disabled,
        max_depth=config.max_depth,
        max_directories=config.max_directories,
    )


def discover_available_skills(
    *,
    home: str | Path | None = None,
    cwd: str | Path | None = None,
    user_home: str | Path | None = None,
) -> list[SkillMetadata]:
    return discover_skill_catalog(home=home, cwd=cwd, user_home=user_home).skills


def available_skills_from_roots(roots: list[SkillRoot]) -> list[SkillMetadata]:
    return skill_catalog_from_roots(roots).skills


def skill_catalog_from_roots(
    roots: list[SkillRoot],
    *,
    disabled: set[str] | frozenset[str] = frozenset(),
    include_disabled: bool = False,
    max_depth: int = 6,
    max_directories: int = 2000,
) -> SkillCatalog:
    merged: dict[str, SkillMetadata] = {}
    diagnostics: list[SkillDiagnostic] = []
    for root in roots:
        if not root.enabled:
            continue
        loader = SkillLoader(
            root.path,
            default_source=root.source,
            default_origin=root.origin,
            max_depth=max_depth,
            max_directories=max_directories,
        )
        catalog = loader.load_catalog()
        diagnostics.extend(catalog.diagnostics)
        for metadata in catalog.skills:
            if metadata.name in disabled:
                if not include_disabled:
                    continue
                metadata = metadata.model_copy(update={"enabled": False})
            existing = merged.get(metadata.name)
            if existing is not None:
                diagnostics.append(
                    SkillDiagnostic(
                        code="shadowed_skill",
                        message=(
                            f"{metadata.location} overrides {existing.location} for skill "
                            f"{metadata.name!r}"
                        ),
                        path=metadata.location,
                    )
                )
            merged[metadata.name] = metadata
    return SkillCatalog(
        skills=sorted(merged.values(), key=lambda item: item.name),
        diagnostics=diagnostics,
    )


def default_skill_roots(
    *,
    home: str | Path | None = None,
    cwd: str | Path | None = None,
    user_home: str | Path | None = None,
    config: SkillConfig | None = None,
) -> list[SkillRoot]:
    ouro_home = _ouro_home(home)
    workspace = Path(cwd).expanduser() if cwd is not None else Path.cwd()
    profile_home = (
        (Path(user_home) if user_home is not None else Path.home()).expanduser().resolve()
    )
    config = config or SkillConfigManager(ouro_home).snapshot().config

    user_roots = [
        _native_root(profile_home / ".agents" / "skills", "user", "agents", config),
        _native_root(profile_home / ".claude" / "skills", "user", "claude", config),
        _native_root(profile_home / ".copilot" / "skills", "user", "copilot", config),
        _native_root(profile_home / ".codex" / "skills", "user", "codex", config),
        _native_root(ouro_home / "skills", "user", "ouro", config),
    ]
    user_paths = {root.path for root in user_roots}
    user_paths.add((Path.home() / ".ouro" / "skills").resolve())

    workspace_roots = [
        _native_root(workspace / ".agents" / "skills", "workspace", "agents", config),
        _native_root(workspace / ".claude" / "skills", "workspace", "claude", config),
        _native_root(workspace / ".github" / "skills", "workspace", "github", config),
        _native_root(workspace / ".codex" / "skills", "workspace", "codex", config),
        _native_root(workspace / ".ouro" / "skills", "workspace", "ouro", config),
    ]
    # User directories retain their scope even when cwd exposes them as workspace roots.
    # This also keeps a custom OURO home from rediscovering ~/.ouro/skills.
    workspace_roots = [root for root in workspace_roots if root.path not in user_paths]

    for item in config.paths:
        base = workspace if item.source == "workspace" else ouro_home
        path = Path(item.path).expanduser()
        if not path.is_absolute():
            path = base / path
        root = SkillRoot(
            path.resolve(),
            item.source,
            "configured",
            enabled=config.enabled and item.enabled,
        )
        if item.source == "workspace":
            workspace_roots.append(root)
        else:
            user_roots.append(root)
    # Later declarations take precedence, including their position in the scan order.
    roots: dict[Path, SkillRoot] = {}
    for root in (*user_roots, *workspace_roots):
        roots.pop(root.path, None)
        roots[root.path] = root
    return list(roots.values())


def _ouro_home(home: str | Path | None) -> Path:
    root_value = home if home is not None else os.environ.get("OURO_HOME")
    return (
        (Path(root_value) if root_value is not None else Path.home() / ".ouro")
        .expanduser()
        .resolve()
    )


def _native_root(
    path: Path,
    source: SkillSource,
    origin: SkillOrigin,
    config: SkillConfig,
) -> SkillRoot:
    source_id = f"{origin}.{source}"
    if source_id not in SKILL_DISCOVERY_SOURCE_IDS:
        raise ValueError(f"unsupported native skill source: {source_id}")
    return SkillRoot(
        path.resolve(),
        source,
        origin,
        enabled=config.enabled and source_id not in config.disabled_sources,
    )
