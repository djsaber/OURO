from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ouro.plugins.builtin import BuiltinPluginFactory
from ouro.plugins.manifest import PLUGIN_API_VERSION, PluginManifest
from ouro.plugins.models import PluginClass, PluginConfigurationRevision, package_digest_for_release


@dataclass(frozen=True)
class PluginRuntimeCandidate:
    """Resolved code and configuration used to build one plugin generation."""

    plugin_class: PluginClass
    manifest: PluginManifest
    release_id: str
    root: Path
    configuration: PluginConfigurationRevision
    source_kind: str
    public_source: str
    execution_api_version: str = PLUGIN_API_VERSION
    factory: BuiltinPluginFactory | None = None

    def __post_init__(self) -> None:
        if not self.release_id:
            raise ValueError("plugin runtime candidate requires a release id")
        if self.plugin_class == "user" and self.factory is not None:
            raise ValueError("user runtime candidate cannot supply a builtin factory")

    @property
    def package_digest(self) -> str | None:
        return package_digest_for_release(self.plugin_class, self.release_id)

    @property
    def plugin_id(self) -> str:
        return self.manifest.plugin_id

    @property
    def version(self) -> str:
        return self.manifest.version


__all__ = ["PluginRuntimeCandidate"]
