from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Mapping

from ouro.application.configuration.facade import ConfigurationFacade
from ouro.application.configuration.views import (
    configuration_change,
    mcp_server_view,
    skill_management_view,
    skill_policy_view,
)
from ouro.application.contracts.configuration import (
    CompactionConfigInput,
    CompactionConfigView,
    MCPServerConfigInput,
    MCPServerConfigView,
    SkillManagementView,
    SkillPolicyView,
)
from ouro.application.models.catalog import RuntimeAdapterCatalog
from ouro.core.cancellation import settle_owned_tasks
from ouro.core.errors import ConfigError
from ouro.core.reasoning import resolve_reasoning
from ouro.mcp.configuration import MCPServerConfigUpdate
from ouro.mcp.models import MCPServerConfig
from ouro.skills.models import SkillMetadata


class LiveConfigurationService:
    """Apply persisted configuration to a running environment with its compensation rules."""

    def __init__(
        self,
        configuration: ConfigurationFacade,
        *,
        mcp_edit_lock: asyncio.Lock,
        skill_edit_lock: asyncio.Lock,
        reconcile_mcp: Callable[[MCPServerConfig], Awaitable[object]],
        refresh_skills: Callable[[tuple[SkillMetadata, ...]], Awaitable[None]],
        available_skills: Callable[[], Awaitable[tuple[SkillMetadata, ...]]],
    ) -> None:
        self.configuration = configuration
        self._mcp_edit_lock = mcp_edit_lock
        self._skill_edit_lock = skill_edit_lock
        self._reconcile_mcp = reconcile_mcp
        self._refresh_skills = refresh_skills
        self._available_skills = available_skills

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
        enabled: bool | None = None,
        source_updates: Mapping[str, bool] | None = None,
    ) -> SkillPolicyView:
        updates = dict(source_updates or {})
        if enabled is None and not updates:
            return await asyncio.to_thread(self.configuration.skill_policy)
        async with self._skill_edit_lock:
            return await _finish_edit(self._apply_skill_discovery(enabled, updates))

    async def _apply_skill_discovery(
        self, enabled: bool | None, updates: dict[str, bool]
    ) -> SkillPolicyView:
        policy = self.configuration.skills.config
        previous, saved = await asyncio.to_thread(
            policy.update_discovery_with_previous,
            enabled=enabled,
            source_updates=updates,
        )
        try:
            await self._refresh_runtime_skills()
        except Exception:
            changed_sources = previous.config.disabled_sources ^ saved.config.disabled_sources
            changed_enabled = previous.config.enabled != saved.config.enabled
            if changed_enabled or changed_sources:
                await asyncio.to_thread(
                    policy.update_discovery,
                    enabled=previous.config.enabled if changed_enabled else None,
                    source_updates={
                        source: source not in previous.config.disabled_sources
                        for source in changed_sources
                    },
                )
            raise
        return skill_policy_view(
            saved, change=configuration_change("skills", "discovery_updated", "next_request")
        )

    async def set_skill_enabled(
        self,
        name: str,
        *,
        enabled: bool,
    ) -> SkillManagementView:
        async with self._skill_edit_lock:
            if any(
                skill.name == name and _plugin_skill_owner(skill) is not None
                for skill in await self._available_skills()
            ):
                raise ConfigError(f"plugin skill {name!r} is managed through its owning plugin")
            return await _finish_edit(self._apply_skill_enabled(name, enabled))

    async def _apply_skill_enabled(self, name: str, enabled: bool) -> SkillManagementView:
        manager = self.configuration.skills
        result, previous = await asyncio.to_thread(
            manager.set_enabled_with_previous, name, enabled=enabled
        )
        try:
            await self._refresh_runtime_skills()
        except Exception:
            if previous != enabled:
                await asyncio.to_thread(manager.config.exchange_enabled, name, enabled=previous)
            raise
        return skill_management_view(result)

    async def _refresh_runtime_skills(self) -> None:
        catalog = await asyncio.to_thread(self.configuration.skills.catalog)
        await self._refresh_skills(tuple(catalog.skills))


async def _finish_edit[T](edit: Coroutine[None, None, T]) -> T:
    task = asyncio.create_task(edit)
    cancelled = await settle_owned_tasks(task)
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


def _plugin_skill_owner(skill: SkillMetadata) -> str | None:
    ouro = skill.extensions.get("ouro")
    if not isinstance(ouro, dict):
        return None
    plugin_id = ouro.get("plugin_id")
    return plugin_id if isinstance(plugin_id, str) and plugin_id else None
