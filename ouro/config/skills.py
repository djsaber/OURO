from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, ValidationError

from ouro.config.file import JsonConfigFile, atomic_config_update
from ouro.core.base import OuroModel
from ouro.core.errors import ConfigError

SkillDiscoverySourceId = Literal[
    "agents.user",
    "claude.user",
    "copilot.user",
    "codex.user",
    "ouro.user",
    "agents.workspace",
    "claude.workspace",
    "github.workspace",
    "codex.workspace",
    "ouro.workspace",
]

SKILL_DISCOVERY_SOURCE_IDS: tuple[SkillDiscoverySourceId, ...] = (
    "agents.user",
    "claude.user",
    "copilot.user",
    "codex.user",
    "ouro.user",
    "agents.workspace",
    "claude.workspace",
    "github.workspace",
    "codex.workspace",
    "ouro.workspace",
)
_SKILL_DISCOVERY_SOURCE_ID_SET = frozenset(SKILL_DISCOVERY_SOURCE_IDS)
_REMOVED_SCAN_FIELDS = frozenset(
    {
        "scan_agents",
        "scan_claude",
        "scan_copilot",
        "scan_codex",
        "scan_github",
    }
)


class SkillPathConfig(OuroModel):
    path: str
    source: Literal["user", "workspace"] = "user"
    enabled: bool = True


SkillInstallScope = Literal["user", "workspace"]


class ManagedSkillRecord(OuroModel):
    name: str
    source: str
    scope: SkillInstallScope
    target: str
    selector: str | None = None
    ref: str | None = None

    @property
    def location(self) -> str:
        return str(Path(self.target) / "SKILL.md")

    @property
    def provenance(self) -> tuple[str, str | None, str | None, SkillInstallScope]:
        return self.source, self.selector, self.ref, self.scope


def _record_for_package(
    records: list[ManagedSkillRecord], name_at: Callable[[Path], str | None]
) -> ManagedSkillRecord | None:
    if len(records) > 1:
        name = name_at(Path(records[0].location))
        return next((record for record in reversed(records) if record.name == name), None)
    return records[0] if records else None


class SkillConfig(OuroModel):
    enabled: bool = True
    paths: list[SkillPathConfig] = Field(default_factory=list)
    disabled: set[str] = Field(default_factory=set)
    enabled_by_location: dict[Path, bool] = Field(default_factory=dict)
    disabled_sources: set[SkillDiscoverySourceId] = Field(default_factory=set)
    max_depth: int = Field(default=6, ge=0, le=12)
    max_directories: int = Field(default=2000, ge=1, le=100_000)
    installed: dict[str, ManagedSkillRecord] = Field(default_factory=dict)

    def install_at(
        self, target: Path, name_at: Callable[[Path], str | None]
    ) -> ManagedSkillRecord | None:
        records = [record for record in self.installed.values() if Path(record.target) == target]
        return _record_for_package(records, name_at)

    def installs_by_location(
        self, install_roots: Collection[Path], name_at: Callable[[Path], str | None]
    ) -> dict[Path, ManagedSkillRecord]:
        groups: dict[Path, list[ManagedSkillRecord]] = defaultdict(list)
        for record in self.installed.values():
            target = Path(record.target)
            if target.parent in install_roots:
                groups[target / "SKILL.md"].append(record)
        selected = {}
        for location, records in groups.items():
            matched = _record_for_package(records, name_at)
            if matched is not None:
                selected[location] = matched
        return selected

    def package_enabled(self, name: str, location: str | Path) -> bool:
        return self.enabled_by_location.get(Path(location), name not in self.disabled)

    def set_package_enabled(self, name: str, location: str | Path, enabled: bool) -> bool:
        location = Path(location)
        previous = self.package_enabled(name, location)
        self.enabled_by_location.pop(location, None)
        if self.package_enabled(name, location) != enabled:
            self.enabled_by_location[location] = enabled
        return previous

    def forget_targets(self, targets: Collection[str]) -> bool:
        paths = {Path(target) for target in targets}
        keys = [key for key, record in self.installed.items() if Path(record.target) in paths]
        for key in keys:
            del self.installed[key]
        return bool(keys)


@dataclass(frozen=True)
class SkillConfigSnapshot:
    config: SkillConfig
    config_path: Path


class SkillConfigManager:
    """Read Ouro-specific skill policy from the shared ``config/config.json`` file."""

    def __init__(self, root: str | Path | None = None) -> None:
        self._file = JsonConfigFile(root)
        self.root = self._file.root
        self.config_path = self._file.path

    def snapshot(self) -> SkillConfigSnapshot:
        _, skills = self._read_skills()
        return self._snapshot_from_section(skills)

    def _snapshot_from_section(self, section: Mapping[str, Any]) -> SkillConfigSnapshot:
        normalized = dict(section)
        removed_fields = sorted(_REMOVED_SCAN_FIELDS & normalized.keys())
        if removed_fields:
            fields = ", ".join(removed_fields)
            raise ConfigError(
                "skills config uses removed scan fields "
                f"({fields}); use disabled_sources with scoped source ids instead"
            )
        paths = normalized.get("paths")
        if isinstance(paths, list):
            normalized["paths"] = [
                {"path": item, "source": "user"} if isinstance(item, str) else item
                for item in paths
            ]
        installed = normalized.get("installed")
        if isinstance(installed, Mapping):
            # Older records used the display name as their key and already stored the target.
            normalized["installed"] = {
                key: {"name": key, **record} if isinstance(record, Mapping) else record
                for key, record in installed.items()
            }
        try:
            config = SkillConfig.model_validate(normalized)
        except ValidationError as exc:
            raise ConfigError(f"invalid skills config: {exc}") from exc
        return SkillConfigSnapshot(config=config, config_path=self.config_path)

    def load_raw(self) -> dict[str, Any]:
        return self._file.read()

    @atomic_config_update
    def exchange_enabled(self, name: str, location: str, *, enabled: bool) -> bool:
        """Set one directory skill's policy and return its value before the write."""
        raw, skills = self._read_skills()
        config = self._snapshot_from_section(skills).config
        previous = config.set_package_enabled(name, location, enabled)
        if previous != enabled:
            skills.update(config.model_dump(mode="json", include={"enabled_by_location"}))
            self._write_skills(raw, skills)
        return previous

    def update_discovery(
        self,
        *,
        enabled: bool | None = None,
        source_updates: Mapping[str, bool] | None = None,
    ) -> SkillConfigSnapshot:
        _, saved = self.update_discovery_with_previous(
            enabled=enabled, source_updates=source_updates
        )
        return saved

    @atomic_config_update
    def update_discovery_with_previous(
        self, *, enabled: bool | None = None, source_updates: Mapping[str, bool] | None = None
    ) -> tuple[SkillConfigSnapshot, SkillConfigSnapshot]:
        raw, skills = self._read_skills()
        previous = self._snapshot_from_section(skills)
        updates = dict(source_updates or {})
        unknown = sorted(set(updates) - _SKILL_DISCOVERY_SOURCE_ID_SET)
        if unknown:
            raise ConfigError(f"unknown skill discovery source: {', '.join(unknown)}")

        disabled_sources: set[str] = set(previous.config.disabled_sources)
        for source_id, source_enabled in updates.items():
            if source_enabled:
                disabled_sources.discard(source_id)
            else:
                disabled_sources.add(source_id)

        if enabled is not None:
            skills["enabled"] = enabled
        if disabled_sources:
            skills["disabled_sources"] = sorted(disabled_sources)
        else:
            skills.pop("disabled_sources", None)
        saved = self._snapshot_from_section(skills)
        self._write_skills(raw, skills)
        return previous, saved

    @atomic_config_update
    def record_installs(
        self,
        records: Sequence[ManagedSkillRecord],
    ) -> SkillConfigSnapshot:
        raw, skills = self._read_skills()
        config = self._snapshot_from_section(skills).config
        config.forget_targets({record.target for record in records})
        for record in records:
            config.installed[record.target] = record
            config.set_package_enabled(record.name, record.location, True)
        skills.update(
            config.model_dump(
                mode="json", include={"installed", "enabled_by_location"}, exclude_none=True
            )
        )
        self._write_skills(raw, skills)
        return self._snapshot_from_section(skills)

    @atomic_config_update
    def forget_installs(self, targets: tuple[str, ...]) -> SkillConfigSnapshot:
        """Forget replaced installation provenance while keeping discovery policy."""
        raw, skills = self._read_skills()
        current = self._snapshot_from_section(skills)
        if not current.config.forget_targets(targets):
            return current
        if current.config.installed:
            skills["installed"] = current.config.model_dump(mode="json", exclude_none=True)[
                "installed"
            ]
        else:
            skills.pop("installed", None)
        self._write_skills(raw, skills)
        return current

    def _read_skills(self) -> tuple[dict[str, Any], dict[str, Any]]:
        raw = self.load_raw()
        section = raw.get("skills")
        if section is None:
            return raw, {}
        if not isinstance(section, Mapping):
            raise ConfigError("skills config must be an object")
        return raw, dict(section)

    def _write_skills(self, raw: Mapping[str, Any], skills: Mapping[str, Any]) -> None:
        self._file.write({**raw, "skills": skills})
