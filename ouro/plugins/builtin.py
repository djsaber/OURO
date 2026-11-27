from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from ouro.plugins.configuration.service import credential_binding_issues
from ouro.plugins.dependencies import BuiltinPluginContract
from ouro.plugins.installation.package import (
    default_configuration,
    validate_manifest_compatibility,
    validate_manifest_resources,
)
from ouro.plugins.manifest import PLUGIN_API_VERSION, PluginManifest
from ouro.plugins.models import PluginConfigurationRevision

if TYPE_CHECKING:
    from ouro.sdk.plugins.v7 import PluginContext


BuiltinPluginFactory = Callable[["PluginContext"], object]


@dataclass(frozen=True)
class BuiltinPluginDefinition:
    """One product-owned plugin release supplied by the composition root."""

    manifest: PluginManifest
    factory: BuiltinPluginFactory | None
    root: Path
    default_enabled: bool = True
    contract_version: int = 1
    execution_api_version: str = PLUGIN_API_VERSION
    configuration: PluginConfigurationRevision = field(init=False)

    def __post_init__(self) -> None:
        root = self.root.expanduser().resolve()
        object.__setattr__(self, "root", root)
        if not root.is_dir():
            raise ValueError(f"builtin plugin root is not a directory: {root}")
        if self.factory is not None and (
            self.manifest.runtime.kind != "python-inprocess" or not callable(self.factory)
        ):
            raise ValueError("a plugin factory must be callable and use python-inprocess")
        validate_manifest_compatibility(self.manifest)
        schema = validate_manifest_resources(
            root, self.manifest, factory_supplied=self.factory is not None
        )
        configuration = default_configuration(self.manifest, schema)
        issues = credential_binding_issues(self.manifest, configuration.credential_refs)
        if schema is not None:
            issues += schema.validate(configuration.values_dict())
        if issues:
            raise ValueError(f"builtin plugin requires configuration: {issues[0].message}")
        object.__setattr__(self, "configuration", configuration)

    @property
    def plugin_id(self) -> str:
        return self.manifest.plugin_id

    @property
    def version(self) -> str:
        return self.manifest.version

    @property
    def release_id(self) -> str:
        """Recovery identity; change only for incompatible persisted execution state."""
        return f"{self.plugin_id}/{self.contract_version}"

    def dependency_contract(self) -> BuiltinPluginContract:
        return BuiltinPluginContract(
            plugin_id=self.plugin_id,
            version=self.version,
            release_id=self.release_id,
            dependencies=tuple(
                (dependency.plugin_id, dependency.version)
                for dependency in self.manifest.dependencies.plugins
            ),
            default_enabled=self.default_enabled,
        )


class BuiltinPluginRegistry:
    """Immutable application inventory of explicitly assembled builtin plugins."""

    def __init__(self, definitions: Iterable[BuiltinPluginDefinition] = ()) -> None:
        indexed: dict[str, BuiltinPluginDefinition] = {}
        for definition in definitions:
            if definition.plugin_id in indexed:
                raise ValueError(f"duplicate builtin plugin id: {definition.plugin_id}")
            indexed[definition.plugin_id] = definition
        self._definitions: Mapping[str, BuiltinPluginDefinition] = MappingProxyType(indexed)

    def get(self, plugin_id: str) -> BuiltinPluginDefinition | None:
        return self._definitions.get(plugin_id)

    def list(self) -> tuple[BuiltinPluginDefinition, ...]:
        return tuple(self._definitions[key] for key in sorted(self._definitions))

    @property
    def plugin_ids(self) -> frozenset[str]:
        return frozenset(self._definitions)

    @property
    def contracts(self) -> dict[str, BuiltinPluginContract]:
        return {
            definition.plugin_id: definition.dependency_contract()
            for definition in self._definitions.values()
        }


EMPTY_BUILTIN_PLUGIN_REGISTRY = BuiltinPluginRegistry()


__all__ = [
    "BuiltinPluginDefinition",
    "BuiltinPluginFactory",
    "BuiltinPluginRegistry",
    "EMPTY_BUILTIN_PLUGIN_REGISTRY",
]
