from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing
from pathlib import Path

from ouro.kernel.values import JsonObject
from ouro.mcp.configuration import MCPConfigStore, MCPServerConfigUpdate, mcp_config_to_public_dict
from ouro.mcp.manager import MCPManager
from ouro.mcp.models import MCPServerConfig, MCPServerRecord
from ouro.tools import ToolRegistry


class MCPRuntimeResource:
    """Own the configured MCP connections for the lifetime of the engine."""

    def __init__(self, manager: MCPManager, config: MCPConfigStore | None = None) -> None:
        self.edit_lock = asyncio.Lock()
        self.config = config
        self.manager = manager
        self._startup_server_ids: tuple[str, ...] = ()

    @classmethod
    def from_config(
        cls,
        root: str | Path,
        registry: ToolRegistry,
    ) -> MCPRuntimeResource:
        manager = MCPManager(registry=registry)
        config = MCPConfigStore(root)
        manager.configure_many(config.snapshot().servers)
        return cls(manager, config)

    async def __aenter__(self) -> MCPRuntimeResource:
        await self.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def start(self) -> None:
        try:
            records = await self.manager.start_auto_background()
            self._startup_server_ids = tuple(record.config.server_id for record in records)
        except asyncio.CancelledError:
            await asyncio.shield(self.manager.close())
            raise
        except Exception:
            await self.manager.close()
            raise

    async def close(self) -> None:
        await self.manager.close()

    @property
    def records(self) -> tuple[MCPServerRecord, ...]:
        """Return the current process-owned server lifecycle records."""

        return tuple(self.manager.list())

    @property
    def startup_records(self) -> tuple[MCPServerRecord, ...]:
        """Return current states for servers scheduled during process startup."""

        records = {record.config.server_id: record for record in self.manager.list()}
        return tuple(
            records[server_id] for server_id in self._startup_server_ids if server_id in records
        )

    async def start_server(self, server_id: str) -> MCPServerRecord:
        return await self.manager.start(server_id)

    async def stop_server(self, server_id: str) -> MCPServerRecord:
        return await self.manager.stop(server_id)

    async def restart_server(self, server_id: str) -> MCPServerRecord:
        return await self.manager.restart(server_id)

    async def refresh_server_tools(self, server_id: str) -> MCPServerRecord:
        await self.manager.refresh_tools(server_id)
        return self.manager.get(server_id)

    def apply_config(self, config: MCPServerConfig) -> MCPServerRecord:
        """Apply saved configuration at the strongest safe runtime boundary."""

        return self.manager.apply_config(config)

    async def reconcile_config(self, config: MCPServerConfig) -> MCPServerRecord:
        """Reconcile saved configuration with the owned live lifecycle."""

        return await self.manager.reconcile_config(config)

    @property
    def startup_configs(self) -> tuple[MCPServerConfig, ...]:
        """Enabled auto-start servers that this process resource will connect."""

        return tuple(
            record.config
            for record in self.manager.list()
            if record.config.enabled and record.config.auto_start
        )

    @staticmethod
    def _status(record: MCPServerRecord) -> JsonObject:
        return {
            "server_id": record.config.server_id,
            "name": record.config.name,
            "transport": record.config.transport,
            "status": record.status,
            "tool_count": len(record.tool_names),
            "error": record.error,
        }

    def statuses(self) -> list[JsonObject]:
        return [self._status(record) for record in self.records]

    async def status_changes(self) -> AsyncGenerator[list[JsonObject]]:
        async with aclosing(self.manager.server_changes()) as changes:
            async for _ in changes:
                yield self.statuses()

    async def control(self, server_id: str, action: str) -> JsonObject:
        operations = {
            "start": self.start_server,
            "stop": self.stop_server,
            "restart": self.restart_server,
            "refresh": self.refresh_server_tools,
        }
        if action not in operations:
            raise ValueError("Unknown MCP action")
        async with self.edit_lock:
            return self._status(await operations[action](server_id))

    async def save(
        self, server_id: str | None, update: JsonObject, *, by_name: bool = False
    ) -> JsonObject:
        if self.config is None:
            raise ValueError("MCP configuration is unavailable")
        change = MCPServerConfigUpdate.model_validate(update)
        async with self.edit_lock:
            previous, saved = await asyncio.to_thread(
                self.config.update_with_previous, server_id, change, by_name=by_name
            )
            try:
                await self.reconcile_config(saved)
            except Exception:
                restored = await asyncio.to_thread(self.config.restore_update, previous, saved)
                if restored is not None:
                    await self.reconcile_config(restored)
                raise
            return mcp_config_to_public_dict(saved) | {"server_id": saved.server_id}

    async def remove(self, server_id: str, *, by_name: bool = False) -> None:
        if self.config is None:
            raise ValueError("MCP configuration is unavailable")
        async with self.edit_lock:
            if by_name:
                server_id = self.config.require_name(server_id).server_id
            if any(row.config.server_id == server_id for row in self.records):
                await self.manager.remove(server_id)
            try:
                await asyncio.to_thread(self.config.remove, server_id)
            except Exception:
                if current := self.config.get(server_id):
                    await self.reconcile_config(current)
                raise
            self._startup_server_ids = tuple(
                sid for sid in self._startup_server_ids if sid != server_id
            )
