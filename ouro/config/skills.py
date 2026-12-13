from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal, Self, get_args

from pydantic import ConfigDict, Field, ValidationError

from ouro.config.file import JsonConfigFile, atomic_config_update
from ouro.kernel.errors import ConfigError
from ouro.kernel.skill import SkillPackageId
from ouro.serialization import OuroModel

SkillDomain = Literal["agents", "ouro", "codex", "claude"]
SkillGranularity = Literal["global", "project"]
SKILL_DOMAINS = get_args(SkillDomain)
SKILL_GRANULARITIES = get_args(SkillGranularity)


class SkillPathConfig(OuroModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    source: Literal["user", "workspace"] = "user"


class SkillDiscoveryConfig(OuroModel):
    model_config = ConfigDict(extra="forbid")
    paths: list[SkillPathConfig] = Field(default_factory=list)
    disabled_domains: set[SkillDomain] = Field(default_factory=set)
    disabled_granularities: set[SkillGranularity] = Field(default_factory=set)
    disabled_packages: set[SkillPackageId] = Field(default_factory=set)

    def loads(self, domain: str, granularity: SkillGranularity) -> bool:
        return (
            domain not in self.disabled_domains and granularity not in self.disabled_granularities
        )

    @classmethod
    def from_section(cls, section: Mapping[str, Any]) -> Self:
        normalized = dict(section)
        normalized.pop("installed", None)
        paths = normalized.get("paths")
        if isinstance(paths, list):
            normalized["paths"] = [
                {"path": item, "source": "user"} if isinstance(item, str) else item
                for item in paths
            ]
        try:
            return cls.model_validate(normalized)
        except ValidationError as exc:
            raise ConfigError(f"invalid skills config: {exc}") from exc


class SkillConfigManager:
    """Read Ouro-specific skill policy from the shared ``config/config.json`` file."""

    def __init__(self, root: str | Path | None = None) -> None:
        self._file = JsonConfigFile(root)
        self.root = self._file.root
        self.config_path = self._file.path

    def discovery(self) -> SkillDiscoveryConfig:
        _, section = self._read_skills()
        return SkillDiscoveryConfig.from_section(section)

    def load_raw(self) -> dict[str, Any]:
        return self._file.read()

    @atomic_config_update
    def set_package_enabled(self, identity: SkillPackageId, *, enabled: bool) -> None:
        raw, skills = self._read_skills()
        policy = SkillDiscoveryConfig.from_section(skills)
        if (identity not in policy.disabled_packages) == enabled:
            return
        if enabled:
            policy.disabled_packages.discard(identity)
        else:
            policy.disabled_packages.add(identity)
        if policy.disabled_packages:
            skills["disabled_packages"] = [
                asdict(item)
                for item in sorted(
                    policy.disabled_packages, key=lambda item: (item.scope, item.folder)
                )
            ]
        else:
            skills.pop("disabled_packages", None)
        self._write_skills(raw, skills)

    @atomic_config_update
    def update_loading(
        self, *, domains: Mapping[str, bool], granularities: Mapping[str, bool]
    ) -> SkillDiscoveryConfig:
        raw, skills = self._read_skills()
        policy = SkillDiscoveryConfig.from_section(skills)
        for field, choices, disabled, updates in (
            ("disabled_domains", SKILL_DOMAINS, policy.disabled_domains, domains),
            (
                "disabled_granularities",
                SKILL_GRANULARITIES,
                policy.disabled_granularities,
                granularities,
            ),
        ):
            if not updates:
                continue
            unknown = set(updates).difference(choices)
            if unknown:
                raise ConfigError(f"unknown skill loading switch: {', '.join(sorted(unknown))}")
            for key in choices:
                if key in updates:
                    if updates[key]:
                        disabled.discard(key)
                    else:
                        disabled.add(key)
            if disabled:
                skills[field] = sorted(disabled)
            else:
                skills.pop(field, None)
        self._write_skills(raw, skills)
        return policy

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
