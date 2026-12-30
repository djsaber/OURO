from __future__ import annotations

from pydantic import ConfigDict, Field, field_validator

from ouro.kernel.host_tools import APPROVAL_EXEMPT_IDENTITIES
from ouro.kernel.permissions import ToolPolicyOverride
from ouro.kernel.program import RUN_CODE_TOOL_NAME
from ouro.serialization import OuroModel

DEFAULT_REVIEWER_ID = "builtin.rules"
DEFAULT_REVIEWER_TIMEOUT_SECONDS = 10.0
_BUILTIN_TOOL_PREFIX = "ouro.host/tools/"


def validate_permission_tool_key(key: str) -> str:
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
        if key in APPROVAL_EXEMPT_IDENTITIES:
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
