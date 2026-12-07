from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Mapping

from ouro.application.configuration.facade import ConfigurationFacade
from ouro.application.configuration.skills import SkillManagement
from ouro.application.configuration.views import (
    mcp_server_view,
)
from ouro.application.contracts.configuration import (
    CompactionConfigInput,
    CompactionConfigView,
    MCPServerConfigInput,
    MCPServerConfigView,
    SkillCatalogView,
    SkillLoadingView,
    SkillToggleView,
)
from ouro.application.models.catalog import RuntimeAdapterCatalog
from ouro.core.callbacks import run_blocking
from ouro.core.cancellation import settle_owned_tasks
from ouro.core.errors import ConfigError
from ouro.core.input_content import SkillPackageId
from ouro.core.reasoning import resolve_reasoning
from ouro.mcp.configuration import MCPServerConfigUpdate
from ouro.mcp.models import MCPServerConfig


class LiveConfigurationService:
    """Apply persisted configuration to a running environment with its compensation rules."""

    def __init__(
        self,
        configuration: ConfigurationFacade,
        *,
        mcp_edit_lock: asyncio.Lock,
        reconcile_mcp: Callable[[MCPServerConfig], Awaitable[object]],
        skill_management: Callable[[bool], Awaitable[SkillManagement]],
    ) -> None:
        self.configuration = configuration
        self._mcp_edit_lock = mcp_edit_lock
        self._reconcile_mcp = reconcile_mcp
        self._skill_management = skill_management

    async def save_compaction(
        self, draft: CompactionConfigInput, *, models: RuntimeAdapterCatalog
    ) -> CompactionConfigView:
        """Validate the live selection before publishing the persisted configuration."""

        def save() -> CompactionConfigView:
            model = None
            if draft.use_default_model:
                model = models.configured_default_model()
            elif draft.provider_id is not None and draft.endpoint_id is not None:
                model = models.resolve(f"{draft.provider_id}/{draft.endpoint_id}")
            if model is not None:
                models.adapter_for(model.key)
                if draft.reasoning is not None:
                    try:
                        resolve_reasoning(model.reasoning, draft.reasoning)
                    except ValueError as exc:
                        raise ConfigError(f"invalid compaction reasoning override: {exc}") from exc
            return self.configuration.save_compaction(draft)

        return await asyncio.to_thread(save)

    async def set_mcp_enabled(
        self,
        server_id: str,
        *,
        enabled: bool,
    ) -> MCPServerConfigView:
        return await self._save_mcp(
            server_id, MCPServerConfigUpdate(enabled=enabled), reapply=False
        )

    async def save_mcp_configuration(
        self, server_id: str | None, update: MCPServerConfigInput
    ) -> MCPServerConfigView:
        change = MCPServerConfigUpdate.model_validate(update.model_dump(exclude_unset=True))
        return await self._save_mcp(server_id, change, reapply=True)

    async def _save_mcp(
        self, server_id: str | None, change: MCPServerConfigUpdate, *, reapply: bool
    ) -> MCPServerConfigView:
        async with self._mcp_edit_lock:
            return await _finish_edit(self._apply_mcp_update(server_id, change, reapply=reapply))

    async def _apply_mcp_update(
        self, server_id: str | None, change: MCPServerConfigUpdate, *, reapply: bool
    ) -> MCPServerConfigView:
        previous, saved = await asyncio.to_thread(
            self.configuration.mcp.update_with_previous, server_id, change
        )
        if not reapply and previous == saved:
            return mcp_server_view(saved)
        try:
            await self._reconcile_mcp(saved)
        except Exception:
            restored = await asyncio.to_thread(
                self.configuration.mcp.restore_update, previous, saved
            )
            if restored is not None:
                await self._reconcile_mcp(restored)
            raise
        return mcp_server_view(saved)

    async def update_skill_discovery(
        self,
        *,
        domains: Mapping[str, bool] | None = None,
        granularities: Mapping[str, bool] | None = None,
    ) -> SkillLoadingView:
        management = await self._skill_management(False)
        return await run_blocking(management.loading, domains=domains, granularities=granularities)

    async def skill_catalog(self, scope: str | None = None) -> SkillCatalogView:
        management = await self._skill_management(True)
        return await run_blocking(management.catalog, scope=scope, include_disabled=True)

    async def set_skill_enabled(
        self, identity: SkillPackageId, *, enabled: bool
    ) -> SkillToggleView:
        management = await self._skill_management(True)
        return await run_blocking(management.set_enabled, identity, enabled=enabled)


async def _finish_edit[T](edit: Coroutine[None, None, T]) -> T:
    task = asyncio.create_task(edit)
    cancelled = await settle_owned_tasks(task)
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result
