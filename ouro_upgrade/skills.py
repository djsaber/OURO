"""Upgrade discovery preferences in a stopped home."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from pydantic import Field, ValidationError

from ouro.config.skills import (
    LEGACY_SKILL_FIELDS,
    SKILL_DOMAINS,
    SkillDiscoveryConfig,
    SkillDomain,
    SkillGranularity,
    SkillPathConfig,
    needs_skill_upgrade,
)
from ouro.core.base import OuroModel
from ouro.core.input_content import SkillPackageId
from ouro.deployment import SessionBackend
from ouro.skills.context import default_skill_roots
from ouro.skills.loader import SkillLoader
from ouro.skills.models import directory_scope, selected_location
from ouro_upgrade import databases
from ouro_upgrade.errors import UpgradeDataError
from ouro_upgrade.files import children, read_json
from ouro_upgrade.workspace import Workspace


class _LegacyPath(SkillPathConfig):
    enabled: bool = True


class _LegacyPolicy(OuroModel):
    scan_agents: bool = True
    scan_claude: bool = True
    scan_codex: bool = True
    enabled: bool = True
    paths: list[_LegacyPath] = Field(default_factory=list)
    disabled_scopes: set[str] = Field(default_factory=set)
    disabled_sources: set[str] = Field(default_factory=set)
    disabled: set[str] = Field(default_factory=set)
    enabled_by_location: dict[Path, bool] = Field(default_factory=dict)


def _workspaces(work: Workspace, backend: SessionBackend) -> set[Path]:
    paths = {Path.cwd().resolve()}
    if work.home.name == ".ouro":
        paths.add(work.home.parent.resolve())
    if work.path("config/tui.json").exists():
        paths.update(
            Path(p).resolve()
            for p in read_json(work, "config/tui.json").get("recent_workspaces", [])
            if Path(p).is_absolute()
        )

    def read_sessions(connection: sqlite3.Connection) -> bool:
        for (workspace,) in connection.execute(
            "SELECT DISTINCT json_extract(payload, '$.workspace') FROM sessions"
        ):
            if workspace and Path(workspace).is_absolute():
                paths.add(Path(workspace).resolve())
        return True

    def read_database(relative: str) -> None:
        def read_copy(connection: sqlite3.Connection) -> bool:
            read_sessions(connection)
            return False

        databases.database(work, relative, read_copy, current=read_sessions)

    if backend == "sqlite":
        read_database("sessions.sqlite3")
    else:
        for directory in children(work.home / "sessions", "*"):
            if not directory.is_dir():
                continue
            relative = directory.relative_to(work.home).as_posix()
            if work.path(relative + "/session-data.sqlite3").exists():
                read_database(relative + "/session-data.sqlite3")
            elif work.path(relative + "/session.json").exists():
                workspace = read_json(work, relative + "/session.json").get("workspace")
                if workspace and Path(workspace).is_absolute():
                    paths.add(Path(workspace).resolve())
    return paths


def _removed_path_indices(
    home: Path, legacy: _LegacyPolicy, selectors: set[str]
) -> tuple[set[int], set[str]]:
    removed = {i for i, item in enumerate(legacy.paths) if not item.enabled}
    matched = set()
    for selector in selectors:
        source_id, *uris = selector.split("@")
        if source_id not in {"configured.user", "configured.workspace"}:
            continue
        for i, declaration in enumerate(legacy.paths):
            if source_id != f"configured.{declaration.source}":
                continue
            if uris:
                workspace = None
                if declaration.source == "workspace":
                    if len(uris) != 2:
                        continue
                    try:
                        workspace = Path.from_uri(uris[0])
                    except ValueError:
                        continue
                root = ((workspace or home) / Path(declaration.path).expanduser()).resolve()
                if directory_scope(root, declaration.source, "configured", workspace) != selector:
                    continue
            removed.add(i)
            matched.add(selector)
    return removed, matched


def _plugin_preferences(
    work: Workspace, selectors: set[str], policy: SkillDiscoveryConfig
) -> set[str]:
    path = "plugins/state.json"
    if not selectors or not work.path(path).exists():
        return set()
    from ouro.plugins.installation.paths import skill_package_folder
    from ouro.plugins.models import PluginStateDocument

    try:
        state = PluginStateDocument.model_validate(read_json(work, path))
    except ValidationError as exc:
        raise UpgradeDataError(f"{path}: cannot resolve disabled plugin skill packages") from exc
    matched = set()
    for selector in selectors:
        plugin_id = selector.removeprefix("plugin:")
        record = state.plugins.get(plugin_id)
        if record is None:
            continue
        for install in record.installs:
            for declaration in install.manifest.contributes.skills:
                policy.disabled_packages.add(
                    SkillPackageId(
                        scope=selector, folder=skill_package_folder(plugin_id, declaration.path)
                    )
                )
                matched.add(selector)
    return matched


def _loading_preferences(
    work: Workspace, legacy: _LegacyPolicy, policy: SkillDiscoveryConfig
) -> tuple[set[int], dict[str, Any]]:
    selectors = legacy.disabled_sources | legacy.disabled_scopes
    removed, matched = _removed_path_indices(work.home, legacy, selectors)
    plugins = _plugin_preferences(work, {s for s in selectors if s.startswith("plugin:")}, policy)
    matched.update(plugins)
    levels: dict[str, SkillGranularity] = {"user": "global", "workspace": "project"}
    sources = {
        f"{domain}.{source}": (domain, level)
        for domain in SKILL_DOMAINS
        for source, level in levels.items()
    }
    for name, (domain, _) in sources.items():
        if not getattr(legacy, f"scan_{domain}", True):
            selectors.add(name)
    previously_open = {
        name
        for name, (domain, level) in sources.items()
        if legacy.enabled and name not in selectors and policy.loads(domain, level)
    }
    cells: dict[SkillGranularity, set[SkillDomain]] = {"global": set(), "project": set()}
    for selector in selectors:
        cell = sources.get(selector.partition("@")[0])
        if cell:
            domain, level = cell
            cells[level].add(domain)
            matched.add(selector)
    if not legacy.enabled:
        policy.disabled_granularities.update(("global", "project"))
    for level, domains in cells.items():
        if domains == set(SKILL_DOMAINS):
            policy.disabled_granularities.add(level)
        if level not in policy.disabled_granularities:
            policy.disabled_domains.update(domains)
    return removed, {
        "legacy_disabled_sources": sorted(selectors),
        "disabled_domains": sorted(policy.disabled_domains),
        "disabled_granularities": sorted(policy.disabled_granularities),
        "expanded_exclusions": sorted(
            name for name in previously_open if not policy.loads(*sources[name])
        ),
        "unmatched_sources": sorted(selectors - matched),
        "plugin_scopes_converted_to_packages": sorted(plugins),
        "removed_path_declarations": [legacy.paths[i].model_dump() for i in sorted(removed)],
        "applies_to": (
            "All workspaces, including new projects. A partial directory exclusion applies "
            "to its entire domain or granularity."
        ),
    }


def skills(work: Workspace, backend: SessionBackend) -> dict[str, Any] | None:
    path = "config/config.json"
    if not work.path(path).exists():
        return None
    raw = read_json(work, path)
    section = raw.get("skills")
    if not isinstance(section, dict):
        return None
    if not needs_skill_upgrade(section):
        return None
    raw_paths = section.get("paths", [])
    if not isinstance(raw_paths, list):
        raise UpgradeDataError(f"{path}: expected a list of skill paths")
    try:
        legacy = _LegacyPolicy.model_validate(
            {**section, "paths": [{"path": p} if isinstance(p, str) else p for p in raw_paths]}
        )
        paths = [p.model_dump(exclude={"enabled"}) for p in legacy.paths]
        policy = SkillDiscoveryConfig.model_validate({**section, "paths": paths})
    except (ValidationError, TypeError) as exc:
        raise UpgradeDataError(f"{path}: invalid legacy skill preferences") from exc
    removed, loading = _loading_preferences(work, legacy, policy)
    workspaces = (
        _workspaces(work, backend) if legacy.disabled or legacy.enabled_by_location else set()
    )
    overrides = {}
    unmatched = set(legacy.enabled_by_location)
    fixed_user = {r.path for r in default_skill_roots(home=work.home, cwd=None, config=policy)}
    for saved, enabled in legacy.enabled_by_location.items():
        location = selected_location(str(saved)) if saved.is_absolute() else None
        if location is None:
            continue
        overrides[location] = (saved, enabled)
        root_path = location.parent.parent
        if (
            root_path not in fixed_user
            and root_path.name == "skills"
            and root_path.parent.name in {".ouro", ".agents", ".claude", ".codex"}
        ):
            workspaces.add(root_path.parent.parent)
    matched_names = set()
    issues: list[dict[str, Any]] = []
    seen = set()
    for workspace in sorted(workspaces):
        for root in default_skill_roots(home=work.home, cwd=workspace, config=policy):
            if root.scope in seen:
                continue
            seen.add(root.scope)
            for doc, (saved, value) in overrides.items():
                if doc.name == "SKILL.md" and doc.parent.parent == root.path:
                    unmatched.discard(saved)
                    if not value:
                        policy.disabled_packages.add(
                            SkillPackageId(scope=root.scope, folder=doc.parent.name)
                        )
            catalog = SkillLoader(root.path, scope=root.scope).load_catalog()
            issues.extend(item.model_dump() for item in catalog.diagnostics)
            for package in catalog.skills:
                if package.name in legacy.disabled:
                    matched_names.add(package.name)
                # The old loader stored the resolved package directory, including for links.
                document = Path(package.location)
                previous = overrides.get(document.parent.resolve() / document.name)
                if previous is not None:
                    saved, value = previous
                    unmatched.discard(saved)
                    if value:
                        policy.disabled_packages.discard(package.identity)
                    else:
                        policy.disabled_packages.add(package.identity)
                elif document not in overrides and package.name in legacy.disabled:
                    policy.disabled_packages.add(package.identity)
    for key in LEGACY_SKILL_FIELDS:
        section.pop(key, None)
    if "paths" in section:
        section["paths"] = [
            {key: value for key, value in item.items() if key != "enabled"}
            if isinstance(item, dict)
            else item
            for i, item in enumerate(raw_paths)
            if i not in removed
        ]
    if policy.disabled_domains:
        section["disabled_domains"] = sorted(policy.disabled_domains)
    if policy.disabled_granularities:
        section["disabled_granularities"] = sorted(policy.disabled_granularities)
    if policy.disabled_packages:
        section["disabled_packages"] = [
            p.model_dump()
            for p in sorted(policy.disabled_packages, key=lambda p: (p.scope, p.folder))
        ]
    work.json(path, raw)
    return {
        "workspaces": sorted(map(str, workspaces)),
        "unmatched_locations": sorted(map(str, unmatched)),
        "unmatched_names": sorted(legacy.disabled - matched_names),
        "loading": loading,
        "diagnostics": issues,
    }
