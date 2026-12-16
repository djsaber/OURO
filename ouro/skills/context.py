from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path

from ouro.config.skills import (
    SKILL_DOMAINS,
    SkillConfigManager,
    SkillDiscoveryConfig,
    SkillGranularity,
)
from ouro.kernel.errors import SkillManagementError
from ouro.kernel.ports.extensions import SkillPackage as RegisteredSkill
from ouro.skills.loader import SkillLoader, load_skill_catalog
from ouro.skills.models import (
    PluginSkillOwner,
    SkillCatalog,
    SkillOrigin,
    SkillPackage,
    SkillSource,
    directory_scope,
    resolve_package_directory,
)


@dataclass(frozen=True)
class SkillRoot:
    path: Path
    source: SkillSource
    origin: SkillOrigin = "configured"
    enabled: bool = True
    workspace: Path | None = None
    package: SkillPackage | None = None

    def __post_init__(self) -> None:
        if self.package is None:
            object.__setattr__(self, "path", self.path.expanduser().resolve())

    def with_loading_policy(self, policy: SkillDiscoveryConfig) -> SkillRoot:
        if self.source == "plugin":
            return self
        domain = self.origin if self.origin in SKILL_DOMAINS else "ouro"
        granularity: SkillGranularity = "global" if self.source == "user" else "project"
        enabled = policy.loads(domain, granularity)
        return self if enabled == self.enabled else replace(self, enabled=enabled)

    @property
    def scope(self) -> str:
        if self.package is not None:
            return self.package.scope
        return directory_scope(self.path, self.source, self.origin, self.workspace)

    @property
    def source_id(self) -> str:
        return self.package.scope if self.package is not None else f"{self.origin}.{self.source}"


@dataclass(frozen=True)
class SkillDirectory:
    """Bind default roots and explicitly supplied packages to one query."""

    home: Path | None
    include_defaults: bool = True
    packages: tuple[SkillPackage, ...] = ()

    def with_declarations(self, skills: tuple[RegisteredSkill, ...]) -> SkillDirectory:
        packages = list(self.packages)
        for skill in skills:
            if skill.owner_id:
                path = Path(skill.location)
                directory = path.parent if path.name == "SKILL.md" else path
                packages.append(
                    SkillPackage(
                        directory,
                        f"plugin:{skill.owner_id}",
                        "plugin",
                        "plugin",
                        PluginSkillOwner(
                            plugin_id=skill.owner_id, plugin_name=skill.owner_name or skill.owner_id
                        ),
                        directory.name,
                    )
                )
        return replace(self, packages=tuple(packages))

    def sources(
        self, workspace: str | Path | None, policy: SkillDiscoveryConfig
    ) -> list[SkillRoot]:
        roots = (
            default_skill_roots(home=self.home, cwd=workspace, config=policy)
            if self.include_defaults
            else []
        )
        project = (
            Path(workspace).expanduser().resolve()
            if workspace is not None and any(p.source == "workspace" for p in self.packages)
            else None
        )
        for package in self.packages:
            path = resolve_package_directory(package.directory)
            if package.source == "workspace" and (
                project is None or not path.resolve().is_relative_to(project)
            ):
                continue
            roots.append(
                SkillRoot(
                    path=path,
                    source=package.source,
                    origin=package.origin,
                    package=replace(package, directory=path),
                ).with_loading_policy(policy)
            )
        return roots

    def inspect(
        self,
        workspace: str | Path | None,
        *,
        include_disabled: bool,
        scope: str | None = None,
        folder: str | None = None,
        path: str | Path | None = None,
    ) -> tuple[list[SkillRoot], SkillCatalog]:
        policy = (
            SkillConfigManager(self.home).discovery()
            if self.home is not None or self.include_defaults
            else SkillDiscoveryConfig()
        )
        roots = self.sources(workspace, policy)
        if scope is not None:
            roots = [root for root in roots if root.scope == scope]
        location = None
        if path is not None:
            roots, location = _validation_targets(roots, Path(path), scoped=scope is not None)
        return roots, catalog_from_sources(roots, policy, include_disabled, location, folder=folder)


def _validation_targets(
    roots: list[SkillRoot], path: Path, *, scoped: bool
) -> tuple[list[SkillRoot], Path | None]:
    target = path.expanduser().absolute()
    is_file = target.is_file()
    if is_file:
        if not target.match("SKILL.md"):
            raise SkillManagementError(f"expected SKILL.md, got: {target}")
        target = target.parent
    if not target.is_dir():
        raise SkillManagementError(f"skill path does not exist: {target}")
    collection = target.resolve()
    matches = [root for root in roots if root.package is None and root.path == collection]
    if matches and not is_file:
        scopes = {root.scope for root in matches}
        return [root for root in roots if root.scope in scopes], collection
    directory = resolve_package_directory(target)
    declared = [root for root in roots if root.package is not None and root.path == directory]
    if declared or is_file or (directory / "SKILL.md").is_file():
        parents = [r for r in roots if r.package is None and r.path == directory.parent]
        matches = [*parents, *declared]
        if matches:
            # Resolve conflicts in the full scope before selecting the requested path.
            scopes = {root.scope for root in matches}
            matches = [root for root in roots if root.scope in scopes]
        elif not scoped:
            matches = [SkillRoot(directory.parent, "user")]
        return matches, directory / "SKILL.md"
    return ([] if scoped else [SkillRoot(collection, "user")]), None


def _owned_roots(roots: list[SkillRoot]) -> list[SkillRoot]:
    owners: dict[Path, SkillRoot] = {}
    for root in sorted(roots, key=lambda r: (r.origin == "configured", r.source != "user")):
        owners.setdefault(root.path, root)
    return list(owners.values())


def catalog_from_sources(
    roots: list[SkillRoot],
    config: SkillDiscoveryConfig | None = None,
    include_disabled: bool = False,
    location: Path | None = None,
    *,
    folder: str | None = None,
) -> SkillCatalog:
    catalog = load_skill_catalog(
        (
            SkillLoader(
                root.path,
                default_source=root.source,
                default_origin=root.origin,
                scope=root.scope,
                resolved=True,
            )
            for root in roots
            if root.enabled and root.package is None
        ),
        packages=(root.package for root in roots if root.enabled and root.package is not None),
        location=location,
        folder=folder,
    )
    disabled = config.disabled_packages if config else set()
    skills = []
    for entry in catalog.skills:
        if entry.identity not in disabled:
            skills.append(entry)
        elif include_disabled:
            skills.append(entry.model_copy(update={"enabled": False}))
    return SkillCatalog(skills=skills, diagnostics=catalog.diagnostics)


def default_skill_roots(
    *,
    home: str | Path | None = None,
    cwd: str | Path | None = ".",
    user_home: str | Path | None = None,
    config: SkillDiscoveryConfig | None = None,
) -> list[SkillRoot]:
    ouro_home = _ouro_home(home)
    workspace = Path(cwd).expanduser().resolve() if cwd is not None else None
    profile_home = (
        (Path(user_home) if user_home is not None else Path.home()).expanduser().resolve()
    )
    config = config or SkillConfigManager(ouro_home).discovery()

    user_roots = [
        SkillRoot(profile_home / ".agents" / "skills", "user", "agents"),
        SkillRoot(profile_home / ".claude" / "skills", "user", "claude"),
        SkillRoot(profile_home / ".codex" / "skills", "user", "codex"),
        SkillRoot(ouro_home / "skills", "user", "ouro"),
    ]
    user_paths = {root.path for root in user_roots}
    if workspace is not None:
        user_paths.add((Path.home() / ".ouro" / "skills").resolve())

    workspace_roots = (
        []
        if workspace is None
        else [
            SkillRoot(workspace / ".agents" / "skills", "workspace", "agents", workspace=workspace),
            SkillRoot(workspace / ".claude" / "skills", "workspace", "claude", workspace=workspace),
            SkillRoot(workspace / ".codex" / "skills", "workspace", "codex", workspace=workspace),
            SkillRoot(workspace / ".ouro" / "skills", "workspace", "ouro", workspace=workspace),
        ]
    )
    # User directories retain their scope even when cwd exposes them as workspace roots.
    # This also keeps a custom OURO home from rediscovering ~/.ouro/skills.

    configured = []
    for item in config.paths:
        base = workspace if item.source == "workspace" else ouro_home
        if base is None:
            continue
        path = Path(item.path).expanduser()
        if not path.is_absolute():
            path = base / path
        root = SkillRoot(
            path, item.source, workspace=workspace if item.source == "workspace" else None
        )
        if item.source == "workspace" and not root.path.is_relative_to(base):
            continue
        configured.append(root)

    roots = [
        root
        for root in [*user_roots, *workspace_roots, *configured]
        if root.source != "workspace" or root.path not in user_paths
    ]
    return [root.with_loading_policy(config) for root in _owned_roots(roots)]


def _ouro_home(home: str | Path | None) -> Path:
    root_value = home if home is not None else os.environ.get("OURO_HOME")
    return (
        (Path(root_value) if root_value is not None else Path.home() / ".ouro")
        .expanduser()
        .resolve()
    )
