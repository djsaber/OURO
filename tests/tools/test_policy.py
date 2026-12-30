from dataclasses import FrozenInstanceError, asdict, replace
from unittest.mock import AsyncMock

import pytest

from ouro.config.permissions import PermissionConfig
from ouro.config.runtime import RuntimeSettingsResolver
from ouro.kernel.tool import ToolDefinition
from ouro.mcp import MCPManager, MCPRuntimeResource
from ouro.mcp.models import MCPRemoteTool, MCPServerConfig
from ouro.mcp.tool_adapter import adapt_mcp_tool
from ouro.tools.builtin.sessions import builtin_session_tools
from ouro.tools.policy import ToolPolicies, policy_entry


def test_pending_legacy_plugin_binding_still_checks_identity_and_effect():
    from ouro.kernel.authorization import CallAuthorization
    from ouro.kernel.tool import ToolCallRecord

    tool = ToolDefinition(
        "save",
        "Save",
        source="user_plugin",
        owner_id="owner",
        identity="owner:save",
        effect="state_changing",
    )
    call = ToolCallRecord(
        "batch", "call", 0, "save", interaction={"binding": tool.binding | {"source": "extension"}}
    )
    assert isinstance(CallAuthorization.begin(call, tool, None), CallAuthorization)
    for changed in (replace(tool, identity="other:save"), replace(tool, effect="read_only")):
        assert CallAuthorization.begin(call, changed, None).status == "failed"


def test_registered_effect_and_variant_are_fixed_at_construction():
    server = MCPServerConfig(server_id="demo", name="Demo", command="example")
    remote = MCPRemoteTool(name="inspect", annotations={"readOnlyHint": True})
    definition = adapt_mcp_tool(server, remote, AsyncMock()).definition
    assert type(definition) is ToolDefinition
    assert definition.effect == "read_only" and definition.execution_effect == "unknown"
    assert definition.binding["effect"] == "unknown"
    assert asdict(definition).keys() == asdict(ToolDefinition("test", "test")).keys()
    with pytest.raises(FrozenInstanceError):
        definition.execution_effect = "read_only"
    trusted = adapt_mcp_tool(
        server.model_copy(update={"trust_annotations": True}), remote, AsyncMock()
    ).definition
    assert trusted.execution_effect == "read_only"
    assert replace(definition, execution_variant="local").binding["execution_variant"] == "local"


def test_user_mcp_and_plugin_mcp_inherit_only_their_own_group():
    server = MCPServerConfig(
        server_id="demo",
        name="Demo",
        command="example",
        policy="deny",
        tool_policy_overrides={"inspect": "allow"},
    )
    permissions = PermissionConfig(
        plugins={"package": "ask"}, tools={"package:demo__inspect": "allow"}
    )
    definition = adapt_mcp_tool(server, MCPRemoteTool(name="inspect"), AsyncMock()).definition
    user = policy_entry(definition, permissions, {"demo": server}.get)
    assert user.policy_override == "allow" and user.inherited_source == "mcp"
    assert user.effective_policy == user.requirement("full_auto") == "deny"
    owned = replace(definition, owner_id="package", identity="package:demo__inspect")
    plugin = policy_entry(owned, permissions, {"demo": server}.get)
    assert plugin.inherited_source == "plugin" and plugin.inherited_policy == "ask"
    assert plugin.effective_policy == plugin.requirement("ask") == "allow"
    assert not plugin.is_user_mcp and plugin.mcp_server_id is None
    for tool in builtin_session_tools().values():
        assert policy_entry(tool, permissions, {}.get).requirement("ask") == "allow"


def test_catalog_keeps_unregistrable_mcp_overrides_editable(tmp_path):
    manager = MCPManager()
    manager.configure(
        MCPServerConfig(
            server_id="demo",
            name="Demo",
            command="example",
            enabled=False,
            tool_policy_overrides={"old.tool": "deny"},
        )
    )
    policies = ToolPolicies(RuntimeSettingsResolver(tmp_path), MCPRuntimeResource(manager))
    (row,) = policies.catalog({})
    assert row.source == "unavailable" and row.mcp_tool_name == "old.tool"
    assert row.policy_override == "deny"
    with pytest.raises(ValueError, match="invalid MCP tool name"):
        adapt_mcp_tool(manager.get("demo").config, MCPRemoteTool(name="old.tool"), AsyncMock())
