from __future__ import annotations

from typing import Literal, get_args

from pydantic import ConfigDict, Field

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
