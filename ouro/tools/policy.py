"""Resolve registered ownership and configured permissions for execution and discovery."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from ouro.config.permissions import PermissionConfig
from ouro.config.runtime import RuntimeSettingsResolver
from ouro.kernel.host_tools import AGENT_CONTROL_TOOL_NAMES, SESSION_TOOLS, host_tool_identity
from ouro.kernel.permissions import AuthorizationRequirement, ToolPolicyEntry
from ouro.kernel.program import RUN_CODE_TOOL_NAME
from ouro.kernel.session import SessionSnapshot
from ouro.kernel.tool import ToolDefinition
from ouro.mcp.models import MCPServerConfig
from ouro.mcp.runtime import MCPRuntimeResource
from ouro.mcp.tool_adapter import configured_tool_name
from ouro.tools.registry import ToolRegistry


def canonical_tool_identity(name: str) -> str:
    """Only registered host tools have an unqualified configuration shorthand."""
    if "/" in name or ":" in name:
        return name
    if (
        name in AGENT_CONTROL_TOOL_NAMES
        or name in SESSION_TOOLS
        or name == RUN_CODE_TOOL_NAME
        or name in ToolRegistry.with_builtins().names()
    ):
        return host_tool_identity(name)
    return name


def policy_entry(
    tool: ToolDefinition,
    permissions: PermissionConfig,
    server: Callable[[str], MCPServerConfig | None],
    *,
    available: bool = True,
) -> ToolPolicyEntry:
    identity = tool.identity or tool.name
    owner = tool.owner_id
    sid = remote = None
    if tool.source == "mcp" and owner is None:
        server_id, remote_name = (
            tool.metadata.get("mcp_server_id"),
            tool.metadata.get("mcp_tool_name"),
        )
        sid = server_id if isinstance(server_id, str) else None
        remote = remote_name if isinstance(remote_name, str) else None
        config = server(sid) if sid else None
        group = config.policy if config else None
        override = config.tool_policy_overrides.get(remote) if config and remote else None
    else:
        group = permissions.plugins.get(owner) if owner else None
        override = permissions.tools.get(identity)
    return ToolPolicyEntry(
        identity=identity,
        name=tool.name,
        display_name=tool.display_name or tool.name,
        source=tool.source if available else "unavailable",
        effect=tool.execution_effect,
        owner_id=owner,
        approval_exempt=tool.approval_exempt,
        ptc_by_default=tool.ptc_by_default,
        policy_override=override,
        inherited_policy=group,
        mcp_server_id=sid,
        mcp_tool_name=remote,
    )


@dataclass(frozen=True, slots=True)
class ToolPolicies:
    settings: RuntimeSettingsResolver
    mcp: MCPRuntimeResource

    def requirement(
        self, session: SessionSnapshot, definition: ToolDefinition
    ) -> AuthorizationRequirement:
        if definition.approval_exempt:
            return "allow"
        entry = policy_entry(definition, self.settings.snapshot().permissions, self._server)
        return entry.requirement(session.meta.approval_mode)

    def _server(self, sid: str) -> MCPServerConfig | None:
        try:
            return self.mcp.manager.get(sid).config
        except KeyError:
            return self.mcp.config.get(sid) if self.mcp.config else None

    def catalog(self, tools: Mapping[str, ToolDefinition]) -> tuple[ToolPolicyEntry, ...]:
        permissions = self.settings.snapshot().permissions
        saved = self.mcp.config.snapshot().servers if self.mcp.config else ()
        servers = {s.server_id: s for s in saved}
        servers.update((r.config.server_id, r.config) for r in self.mcp.records)
        rows = [policy_entry(tools[name], permissions, servers.get) for name in sorted(tools)]
        # Keep disconnected and uninstalled tools addressable so overrides can be cleared.
        seen = {item.identity for item in rows}
        for identity in sorted(permissions.tools.keys() - seen):
            owner = identity.partition(":")[0] if ":" in identity else None
            missing = ToolDefinition(identity, "", identity=identity, owner_id=owner)
            rows.append(policy_entry(missing, permissions, servers.get, available=False))
        connected = {(item.mcp_server_id, item.mcp_tool_name) for item in rows}
        for server in sorted(servers.values(), key=lambda s: (s.name.casefold(), s.server_id)):
            for remote in sorted(server.tool_policy_overrides):
                if (server.server_id, remote) in connected:
                    continue
                name = configured_tool_name(server.server_id, remote)
                missing = ToolDefinition(
                    name,
                    "",
                    identity=host_tool_identity(name),
                    source="mcp",
                    display_name=f"{server.name}: {remote}",
                    metadata={"mcp_server_id": server.server_id, "mcp_tool_name": remote},
                )
                rows.append(policy_entry(missing, permissions, servers.get, available=False))
        return tuple(rows)
