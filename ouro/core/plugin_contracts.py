from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import ConfigDict, Field

from ouro.core.base import OuroModel

PluginClass = Literal["builtin", "user"]


def plugin_class_from_metadata(value: object) -> PluginClass | None:
    if value == "builtin":
        return "builtin"
    if value == "user":
        return "user"
    return None


@dataclass(frozen=True)
class PluginSkillPackage:
    plugin_id: str
    plugin_name: str
    contribution_id: str
    directory: Path
    folder: str


class PluginImplementation(OuroModel):
    """Immutable identity of one participant in accepted plugin work."""

    model_config = ConfigDict(frozen=True)

    plugin_id: str = Field(min_length=1)
    plugin_class: PluginClass
    release_id: str = Field(min_length=1)
    configuration_revision_id: str = Field(min_length=1)
    execution_contract_hash: str = Field(min_length=1)
