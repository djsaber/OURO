from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path

from ouro.config.skills import (
    SkillConfigManager,
    SkillDiscoveryConfig,
    SkillInstallScope,
)
from ouro.skills.loader import SkillLoader, load_skill_catalog
from ouro.skills.models import (
    SkillCatalog,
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
    host_entries: tuple[SkillMetadata, ...] = ()

    @classmethod
    def bind(cls, home: Path, cwd: Path, initial: tuple[SkillMetadata, ...]) -> SkillDirectory:
        source = cls(home, cwd, initial)
        # A previously discovered document must not reappear if its root is later removed.
        return replace(source, host_entries=source.external_entries())

    def external_entries(self, roots: list[SkillRoot] | None = None) -> tuple[SkillMetadata, ...]:
        if not self.host_entries:
            return ()
        if roots is None:
            roots = default_skill_roots(home=self.home, cwd=self.cwd)
        return tuple(
            entry
            for entry in self.host_entries
            if not any(Path(entry.location).is_relative_to(root.path) for root in roots)
        )

    def __call__(self) -> tuple[SkillMetadata, ...]:
        policy = SkillConfigManager(self.home).discovery()
        roots, catalog = self.inspect(policy, include_disabled=False)
        return (*self.external_entries(roots), *catalog.skills)

    def inspect(
        self, policy: SkillDiscoveryConfig, *, include_disabled: bool, location: Path | None = None
    ) -> tuple[list[SkillRoot], SkillCatalog]:
        roots = default_skill_roots(home=self.home, cwd=self.cwd, config=policy)
        return roots, _scan(roots, policy, include_disabled, location)


def discover_skill_catalog(
    *,
    home: str | Path | None = None,
    cwd: str | Path | None = None,
    user_home: str | Path | None = None,
    include_disabled: bool = False,
) -> SkillCatalog:
    ouro_home = _ouro_home(home)
    config = SkillConfigManager(ouro_home).discovery()
    if not config.enabled:
        return SkillCatalog()
    roots = default_skill_roots(
        home=ouro_home,
        cwd=cwd,
        user_home=user_home,
        config=config,
    )
    return _scan(roots, config, include_disabled)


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
    enabled_by_location: dict[str, bool] | None = None,
    include_disabled: bool = False,
    max_depth: int = 6,
    max_directories: int = 2000,
) -> SkillCatalog:
    policy = SkillDiscoveryConfig.model_construct(
        disabled=disabled,
        enabled_by_location={
            Path(path): enabled for path, enabled in (enabled_by_location or {}).items()
        },
        max_depth=max_depth,
        max_directories=max_directories,
    )
    return _scan(roots, policy, include_disabled)


def _scan(
    roots: list[SkillRoot],
    config: SkillDiscoveryConfig,
    include_disabled: bool,
    location: Path | None = None,
) -> SkillCatalog:
    enabled_roots: dict[Path, SkillRoot] = {}
    for root in roots:
        if root.enabled:
            enabled_roots.pop(root.path, None)
            enabled_roots[root.path] = root
    loaders = (
        SkillLoader(
            root.path,
            default_source=root.source,
            default_origin=root.origin,
            max_depth=config.max_depth,
            max_directories=config.max_directories,
        )
        for root in enabled_roots.values()
    )
    catalog = load_skill_catalog(loaders, location=location)
    skills = []
    for entry in catalog.skills:
        if config.package_enabled(entry.name, entry.location):
            skills.append(entry)
        elif include_disabled:
            skills.append(entry.model_copy(update={"enabled": False}))
    return SkillCatalog(skills=skills, diagnostics=catalog.diagnostics)


def native_skill_roots(home: Path, cwd: Path) -> dict[SkillInstallScope, Path]:
    return {"workspace": cwd / ".ouro" / "skills", "user": home / "skills"}


def default_skill_roots(
    *,
    home: str | Path | None = None,
    cwd: str | Path | None = None,
    user_home: str | Path | None = None,
    config: SkillDiscoveryConfig | None = None,
) -> list[SkillRoot]:
    ouro_home = _ouro_home(home)
    workspace = Path(cwd).expanduser() if cwd is not None else Path.cwd()
    profile_home = (
        (Path(user_home) if user_home is not None else Path.home()).expanduser().resolve()
    )
    config = config or SkillConfigManager(ouro_home).discovery()
    native = native_skill_roots(ouro_home, workspace)

    user_roots = [
        _native_root(profile_home / ".agents" / "skills", "user", "agents", config),
        _native_root(profile_home / ".claude" / "skills", "user", "claude", config),
        _native_root(profile_home / ".copilot" / "skills", "user", "copilot", config),
        _native_root(profile_home / ".codex" / "skills", "user", "codex", config),
        _native_root(native["user"], "user", "ouro", config),
    ]
    user_paths = {root.path for root in user_roots}
    user_paths.add((Path.home() / ".ouro" / "skills").resolve())

    workspace_roots = [
        _native_root(workspace / ".agents" / "skills", "workspace", "agents", config),
        _native_root(workspace / ".claude" / "skills", "workspace", "claude", config),
        _native_root(workspace / ".github" / "skills", "workspace", "github", config),
        _native_root(workspace / ".codex" / "skills", "workspace", "codex", config),
        _native_root(native["workspace"], "workspace", "ouro", config),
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
    return [*user_roots, *workspace_roots]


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
    config: SkillDiscoveryConfig,
) -> SkillRoot:
    return SkillRoot(
        path.resolve(),
        source,
        origin,
        enabled=config.enabled and f"{origin}.{source}" not in config.disabled_sources,
    )
