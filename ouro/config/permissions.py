from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ConfigDict, Field, field_validator

from ouro.config.file import JsonConfigFile
from ouro.config.sections import optional_section
from ouro.kernel.errors import ConfigError
from ouro.kernel.host_tools import APPROVAL_EXEMPT_IDENTITIES
from ouro.kernel.permissions import TOOL_POLICY_OVERRIDES, ToolPolicyOverride
from ouro.kernel.program import RUN_CODE_TOOL_NAME
from ouro.serialization import OuroModel

DEFAULT_REVIEWER_ID = "builtin.rules"
DEFAULT_REVIEWER_TIMEOUT_SECONDS = 10.0
_BUILTIN_TOOL_PREFIX = "ouro.host/tools/"


def validate_permission_tool_key(key: str, *, clearing: bool = False) -> str:
    """Validate canonical registration identity keys for permissions.tools."""

    if not isinstance(key, str) or not key or any(ch.isspace() for ch in key):
        raise ValueError(
            f"invalid tool permission key {key!r}: use 'ouro.host/tools/<Name>' "
            "or '<plugin_id>:<tool_name>'"
        )
    if key.startswith(_BUILTIN_TOOL_PREFIX):
        name = key.removeprefix(_BUILTIN_TOOL_PREFIX)
        if not name or "/" in name or ":" in name:
            raise ValueError(f"invalid built-in tool permission key: {key!r}")
        if not clearing and key in APPROVAL_EXEMPT_IDENTITIES:
            raise ValueError(f"{key} is exempt from approval control")
        if name == RUN_CODE_TOOL_NAME:
            raise ValueError(
                f"invalid tool permission key {key!r}: {RUN_CODE_TOOL_NAME} is the PTC execution "
                "carrier and is controlled by tool_execution.ptc.enabled, not permissions.tools"
            )
        if "__" in name:
            raise ValueError(
                f"invalid tool permission key {key!r}: configure user MCP server policies "
                "in mcp.json (policy / tool_policy_overrides) instead of permissions.tools"
            )
        return key
    if ":" in key:
        owner, _, tool = key.partition(":")
        if not owner or not tool or "/" in owner or ":" in tool:
            raise ValueError(f"invalid plugin tool permission key: {key!r}")
        return key
    raise ValueError(
        f"invalid tool permission key {key!r}: bare tool names are not supported; "
        f"use 'ouro.host/tools/{key}' for built-in tools or '<plugin_id>:<tool_name>' "
        "for plugin tools"
    )


class PermissionConfig(OuroModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, hide_input_in_errors=True)

    tools: dict[str, ToolPolicyOverride] = Field(default_factory=dict)
    plugins: dict[str, ToolPolicyOverride] = Field(default_factory=dict)
    reviewer_id: str = Field(default=DEFAULT_REVIEWER_ID, min_length=1)
    reviewer_timeout_seconds: float = Field(default=DEFAULT_REVIEWER_TIMEOUT_SECONDS, gt=0, le=300)

    @field_validator("tools")
    @classmethod
    def _validate_tools(cls, value: dict[str, ToolPolicyOverride]) -> dict[str, ToolPolicyOverride]:
        for key in value:
            validate_permission_tool_key(key)
        return value

    @field_validator("plugins")
    @classmethod
    def _validate_plugins(
        cls, value: dict[str, ToolPolicyOverride]
    ) -> dict[str, ToolPolicyOverride]:
        if any(not key.strip() for key in value):
            raise ValueError("plugin id cannot be empty")
        return value

    @field_validator("reviewer_id")
    @classmethod
    def _validate_reviewer_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("reviewer_id must not be blank")
        return cleaned


@dataclass(frozen=True)
class PermissionConfigSnapshot:
    tools: dict[str, ToolPolicyOverride]
    plugins: dict[str, ToolPolicyOverride]
    reviewer_id: str
    reviewer_timeout_seconds: float
    config_path: Path


class PermissionConfigManager:
    """Manage persisted tool policy overrides and approval reviewer settings."""

    def __init__(self, root: str | Path | None = None) -> None:
        self._file = JsonConfigFile(root)
        self.root = self._file.root
        self.config_path = self._file.path

    def snapshot(self) -> PermissionConfigSnapshot:
        config = optional_section(
            "permissions", self.load_raw().get("permissions"), PermissionConfig
        )
        return self._snapshot(config)

    def update(
        self,
        *,
        tool_policy: tuple[str, ToolPolicyOverride | None] | None = None,
        plugin_policy: tuple[str, ToolPolicyOverride | None] | None = None,
        reviewer_id: str | None = None,
        timeout_seconds: float | None = None,
    ) -> PermissionConfigSnapshot:
        if tool_policy is not None and plugin_policy is not None:
            raise ConfigError("tool_policy and plugin_policy are mutually exclusive")
        validated_tool: tuple[str, ToolPolicyOverride | None] | None = None
        if tool_policy is not None:
            identity, policy = tool_policy
            try:
                key = validate_permission_tool_key(identity, clearing=policy is None)
            except ValueError as exc:
                raise ConfigError(str(exc)) from exc
            validated_tool = (key, _validated_policy(policy) if policy is not None else None)
        validated_plugin: tuple[str, ToolPolicyOverride | None] | None = None
        if plugin_policy is not None:
            plugin_id, policy = plugin_policy
            if not plugin_id or not plugin_id.strip():
                raise ConfigError("plugin id cannot be empty")
            validated_plugin = (
                plugin_id.strip(),
                _validated_policy(policy) if policy is not None else None,
            )
        with self._file.edit() as document:
            section = document.get("permissions")
            # Clear legacy overrides one at a time. Other obsolete keys must neither
            # block this repair nor be deleted as a side effect.
            legacy = {}
            if validated_tool and validated_tool[1] is None and isinstance(section, dict):
                existing = section.get("tools")
                if isinstance(existing, dict):
                    existing.pop(validated_tool[0], None)
                    if validated_tool[0] in APPROVAL_EXEMPT_IDENTITIES:
                        legacy = {
                            k: existing.pop(k) for k in APPROVAL_EXEMPT_IDENTITIES & existing.keys()
                        }
            current = optional_section("permissions", section, PermissionConfig)
            payload = current.model_dump()
            if validated_tool and validated_tool[1] is not None:
                payload["tools"][validated_tool[0]] = validated_tool[1]
            if validated_plugin is not None:
                pid, policy = validated_plugin
                plugins = dict(payload["plugins"])
                if policy is None:
                    plugins.pop(pid, None)
                else:
                    plugins[pid] = policy
                payload["plugins"] = plugins
            if reviewer_id is not None:
                payload["reviewer_id"] = reviewer_id
            if timeout_seconds is not None:
                payload["reviewer_timeout_seconds"] = timeout_seconds
            try:
                updated = PermissionConfig.model_validate(payload)
            except ValueError as exc:
                raise ConfigError(f"invalid permissions config: {exc}") from exc
            self._write_section(document, updated)
            if legacy:
                document.setdefault("permissions", {}).setdefault("tools", {}).update(legacy)
        return self._snapshot(updated)

    def set_tool_policy(
        self, tool_identity: str, policy: ToolPolicyOverride
    ) -> PermissionConfigSnapshot:
        return self.update(tool_policy=(tool_identity, policy))

    def clear_tool_policy(self, tool_identity: str) -> PermissionConfigSnapshot:
        return self.update(tool_policy=(tool_identity, None))

    def set_plugin_policy(
        self, plugin_id: str, policy: ToolPolicyOverride
    ) -> PermissionConfigSnapshot:
        return self.update(plugin_policy=(plugin_id, policy))

    def clear_plugin_policy(self, plugin_id: str) -> PermissionConfigSnapshot:
        return self.update(plugin_policy=(plugin_id, None))

    def set_reviewer(
        self,
        reviewer_id: str | None = None,
        *,
        timeout_seconds: float | None = None,
    ) -> PermissionConfigSnapshot:
        return self.update(reviewer_id=reviewer_id, timeout_seconds=timeout_seconds)

    @staticmethod
    def _write_section(document: dict[str, Any], config: PermissionConfig) -> None:
        dumped = config.model_dump(exclude_defaults=True)
        if dumped:
            document["permissions"] = dumped
        else:
            document.pop("permissions", None)

    def _snapshot(self, config: PermissionConfig) -> PermissionConfigSnapshot:
        return PermissionConfigSnapshot(
            tools=config.tools,
            plugins=config.plugins,
            reviewer_id=config.reviewer_id,
            reviewer_timeout_seconds=config.reviewer_timeout_seconds,
            config_path=self.config_path,
        )

    def load_raw(self) -> dict[str, Any]:
        return self._file.read()


def _validated_policy(policy: ToolPolicyOverride) -> ToolPolicyOverride:
    if policy not in TOOL_POLICY_OVERRIDES:
        raise ConfigError(f"invalid tool policy override: {policy}")
    return policy


def permission_config_to_public_dict(snapshot: PermissionConfigSnapshot) -> dict[str, Any]:
    return {
        "tools": snapshot.tools,
        "plugins": snapshot.plugins,
        "reviewer_id": snapshot.reviewer_id,
        "reviewer_timeout_seconds": snapshot.reviewer_timeout_seconds,
        "config_path": str(snapshot.config_path),
    }
