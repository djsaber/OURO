from __future__ import annotations

from dataclasses import dataclass

from ouro.config.presentation import configuration_change
from ouro.config.views import (
    ConfigurationChange,
    MCPConfigCatalogView,
    MCPConnectionCheckView,
    MCPServerConfigInput,
    MCPServerConfigView,
)
from ouro.kernel.errors import ConfigError
from ouro.kernel.redaction import redact_text
from ouro.mcp import (
    MCPConfigStore,
    MCPServerConfigUpdate,
    check_mcp_server_connection,
    mcp_server_view,
)


@dataclass(frozen=True)
class MCPSettings:
    store: MCPConfigStore

    def mcp_catalog(
        self,
        *,
        change: ConfigurationChange | None = None,
    ) -> MCPConfigCatalogView:
        snapshot = self.store.snapshot()
        return MCPConfigCatalogView(
            config_path=str(snapshot.config_path),
            servers=[mcp_server_view(config) for config in snapshot.servers],
            change=change,
        )

    def mcp_server(self, server_id: str) -> MCPServerConfigView:
        config = self.store.get(server_id)
        if config is None:
            raise ConfigError("MCP server not found")
        return mcp_server_view(config)

    def mcp_server_by_name(self, name: str) -> MCPServerConfigView:
        config = self.store.find_by_name(name)
        if config is None:
            raise ConfigError(f"MCP server not found: {name}")
        return mcp_server_view(config)

    def set_mcp_server_by_name(
        self, name: str, update: MCPServerConfigUpdate
    ) -> MCPServerConfigView:
        return mcp_server_view(self.store.set_by_name(name, update))

    def save_mcp_server(
        self,
        server_id: str | None,
        update: MCPServerConfigUpdate | MCPServerConfigInput,
    ) -> MCPServerConfigView:
        if isinstance(update, MCPServerConfigInput):
            update = MCPServerConfigUpdate.model_validate(
                update.model_dump(mode="python", exclude_unset=True)
            )
        return mcp_server_view(self.store.update(server_id, update))

    def remove_mcp_server(self, server_id: str) -> MCPConfigCatalogView:
        self.store.remove(server_id)
        return self.mcp_catalog(change=configuration_change("mcp", "removed", "next_runtime"))

    async def check_mcp_server(self, server_id: str) -> MCPConnectionCheckView:
        config = self.store.get(server_id)
        if config is None:
            raise ConfigError("MCP server not found")
        result = await check_mcp_server_connection(config)
        return MCPConnectionCheckView(
            ok=result.ok,
            status=result.status,
            server=mcp_server_view(config),
            server_info=(
                result.server_info.model_dump(mode="json")
                if result.server_info is not None
                else None
            ),
            tool_names=result.tool_names,
            error=redact_text(result.error) if result.error is not None else None,
            diagnostics=result.public_diagnostics(),
        )
