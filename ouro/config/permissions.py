from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from ouro.config.file import JsonConfigFile
from ouro.config.sections import optional_section
from ouro.kernel.errors import ConfigError
from ouro.kernel.permissions import PermissionMode
from ouro.serialization import OuroModel


class PermissionConfig(OuroModel):
    tools: dict[str, PermissionMode] = Field(default_factory=dict)
    plugins: dict[str, PermissionMode] = Field(default_factory=dict)


@dataclass(frozen=True)
class PermissionConfigSnapshot:
    tools: dict[str, PermissionMode]
    plugins: dict[str, PermissionMode]
    config_path: Path


class PermissionConfigManager:
    """Manage persisted tool permission overrides."""

    def __init__(self, root: str | Path | None = None) -> None:
        self._file = JsonConfigFile(root)
        self.root = self._file.root
        self.config_path = self._file.path

    def snapshot(self) -> PermissionConfigSnapshot:
        config = optional_section(
            "permissions", self.load_raw().get("permissions"), PermissionConfig
        )
        return PermissionConfigSnapshot(config.tools, config.plugins, self.config_path)

    def set_tool_mode(self, tool_name: str, mode: PermissionMode) -> PermissionConfigSnapshot:
        return self._update_override("tools", tool_name, _validated_mode(mode))

    def clear_tool_mode(self, tool_name: str) -> PermissionConfigSnapshot:
        return self._update_override("tools", tool_name, None)

    def set_plugin_mode(self, plugin_id: str, mode: PermissionMode) -> PermissionConfigSnapshot:
        if not plugin_id:
            raise ConfigError("plugin id cannot be empty")
        return self._update_override("plugins", plugin_id, _validated_mode(mode))

    def clear_plugin_mode(self, plugin_id: str) -> PermissionConfigSnapshot:
        return self._update_override("plugins", plugin_id, None)

    def _update_override(
        self, scope: Literal["tools", "plugins"], identity: str, mode: PermissionMode | None
    ) -> PermissionConfigSnapshot:
        with self._file.edit() as document:
            config = optional_section("permissions", document.get("permissions"), PermissionConfig)
            overrides = config.tools if scope == "tools" else config.plugins
            if mode is None:
                overrides.pop(identity, None)
            else:
                overrides[identity] = mode
            if config.tools or config.plugins:
                document["permissions"] = config.model_dump(exclude_defaults=True)
            else:
                document.pop("permissions", None)
        return PermissionConfigSnapshot(config.tools, config.plugins, self.config_path)

    def load_raw(self) -> dict[str, Any]:
        return self._file.read()


def _validated_mode(mode: PermissionMode) -> PermissionMode:
    if mode not in ("auto", "approval", "deny"):
        raise ConfigError(f"invalid permission mode: {mode}")
    return mode


def permission_config_to_public_dict(snapshot: PermissionConfigSnapshot) -> dict[str, Any]:
    return {
        "tools": snapshot.tools,
        "plugins": snapshot.plugins,
        "config_path": str(snapshot.config_path),
    }
