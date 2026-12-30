"""Local provider, execution, skill and transfer operations."""

import asyncio
from asyncio import to_thread
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from ouro.auth.operations import ProviderAuthService
from ouro.bootstrap import LocalSettings, build_configuration, open_provider_auth
from ouro.config import views
from ouro.config.agent_profiles import (
    AgentDefinitionCatalogView,
    AgentDefinitionDetail,
    AgentProfiles,
    AgentToolOptionView,
)
from ouro.config.agents import AgentRuntimeConfig, AgentRuntimeUpdate
from ouro.config.endpoints import EndpointChanges
from ouro.config.models import AvailableModel, ModelCatalog
from ouro.config.permissions import PermissionConfig
from ouro.config.runtime import ToolExecutionUpdate
from ouro.config.tool_execution import ToolExecutionConfig
from ouro.config.views import ProviderDefinitionOptions
from ouro.kernel.delegation import AgentProfileContent
from ouro.kernel.errors import ConfigError
from ouro.kernel.permissions import ToolPolicyEntry, ToolPolicyOverride
from ouro.kernel.session import DEFAULT_MODEL
from ouro.kernel.skill import SkillPackageId
from ouro.mcp.configuration import mcp_server_view
from ouro.mcp.connection_check import MCPConnectionCheckResult, check_mcp_server_connection
from ouro.serialization.input import (
    InputContent,
    InputFile,
    InputFileReference,
)
from ouro.server.client import EngineClient
from ouro.transfer.service import (
    DataTransferService,
)
from ouro.tui.runtime import decoders as decode


def _read[**P, T](operation: Callable[P, T]) -> Callable[P, Awaitable[T]]:
    async def read(*args: P.args, **kwargs: P.kwargs) -> T:
        return await to_thread(operation, *args, **kwargs)

    return read


class ConfigGateway:
    """Own local settings, credentials and blocking file operations."""

    def __init__(
        self,
        home: Path,
        settings: LocalSettings | None,
        capabilities: Callable[[], Awaitable[dict[str, Any]]],
        engine: Callable[[], EngineClient],
        workspace: Callable[[], str | None],
        changed: Callable[[], None],
    ):
        self._home = home
        self._get_workspace = workspace
        self._capabilities = capabilities
        self._engine = engine
        self.changed = changed
        self._auth: ProviderAuthService | None = None
        self._resources = AsyncExitStack()
        self._transfer = DataTransferService(home)

        self._local = settings or build_configuration(home)
        self._models = ModelCatalog(self._local.models.providers)
        local = self._local
        self.models = _read(self._models.available_models)
        self.default_model = _read(self._models.current_model)
        self.reasoning = _read(self._models.model_reasoning)
        self.provider_catalog = _read(local.models.provider_catalog)
        self.provider_endpoints = _read(local.models.endpoint_catalog)
        self.reset_provider = self._writer(local.models.reset_provider)
        self.remove_provider = self._writer(local.models.remove_provider)
        self.remove_endpoint = self._writer(local.models.remove_endpoint)
        self.runtime = _read(local.execution.snapshot)
        self.set_approval_reviewer = self._writer(local.execution.update_permissions)
        self.set_auto_compaction = self._writer(local.execution.set_auto_compaction)
        self.save_compaction_configuration = self._writer(local.execution.save_compaction)
        self.update_queued_inputs = self._writer(local.execution.update_queued_inputs)
        self.prompt_configuration = _read(local.prompts.snapshot)
        self.save_prompt = self._writer(local.prompts.save_entry)
        self.remove_prompt = self._writer(local.prompts.remove_entry)
        self.set_prompt_enabled = self._writer(local.prompts.set_enabled)
        self.move_prompt = self._writer(local.prompts.move_entry)
        self.transfer_data = self._writer(self._transfer.transfer)
        self.data_archive_kind = _read(self._transfer.archive_kind)
        self.data_transfer_items = _read(self._transfer.selection_items)
        self.skill_policy = _read(local.skills.loading)
        self.update_skill_discovery = self._writer(local.skills.loading)

    def _writer[**P, T](self, operation: Callable[P, T]) -> Callable[P, Awaitable[T]]:
        async def write(*args: P.args, **kwargs: P.kwargs) -> T:
            return await self._write(operation, *args, **kwargs)

        return write

    async def start(self) -> None:
        self._auth = await self._resources.enter_async_context(open_provider_auth(self._home))

    async def close(self) -> None:
        self._auth = None
        await self._resources.aclose()

    async def _write[**P, T](
        self, operation: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
    ) -> T:
        try:
            return await to_thread(operation, *args, **kwargs)
        finally:
            self.changed()

    async def resolve_model(self, route: str | None) -> AvailableModel:
        if not route or route == DEFAULT_MODEL:
            return await self.default_model()
        return await to_thread(self._models.resolve_model, route)

    async def skill_invocation_options(self) -> tuple[views.SkillView, ...]:
        catalog = await self.skill_catalog(include_disabled=False)
        return tuple(catalog.skills)

    async def reference_files(self, paths: tuple[Path, ...]) -> tuple[InputFile, ...]:
        workspace = self._get_workspace()

        def capture() -> tuple[InputFile, ...]:
            items = []
            root = Path(workspace).resolve() if workspace is not None else None
            for path in paths:
                resolved = path.resolve(strict=True)
                if not resolved.is_file():
                    raise ValueError(f"Not a regular file: {path}")
                items.append(
                    InputFileReference(
                        name=path.name,
                        path=str(resolved),
                        workspace=str(root)
                        if root is not None and resolved.is_relative_to(root)
                        else None,
                    )
                )
            return tuple(items)

        return await to_thread(capture)

    async def resolve_draft_skills(self, draft: InputContent) -> tuple[InputContent, list[str]]:
        result = await self._engine().request(
            "POST",
            "/v1/skills/resolve",
            workspace=self._get_workspace(),
            skills=draft.model_dump(mode="json", include={"skills"})["skills"],
        )
        return InputContent.model_validate(
            draft.model_dump() | {"skills": result["skills"]}
        ), result["problems"]

    async def configured_default_model(self) -> AvailableModel | None:
        try:
            return await to_thread(self._models.configured_default_model)
        except ConfigError:
            return None

    def provider_auth(self) -> ProviderAuthService:
        if self._auth is None:
            raise ConfigError("Sign-in settings are unavailable here.")
        return self._auth

    async def provider_templates(self) -> tuple[views.ProviderTemplateView, ...]:
        catalog = await to_thread(self._local.models.provider_template_catalog)
        return tuple(catalog.templates)

    async def add_provider(self, draft: ProviderDefinitionOptions) -> views.ProviderView:
        catalog = await self._write(self._local.models.add_provider, **draft)
        return next(p for p in catalog.providers if p.provider_id == catalog.changed_provider_id)

    async def update_provider(
        self, provider_id: str, draft: ProviderDefinitionOptions
    ) -> views.ProviderView:
        return await self._write(self._update_provider, provider_id, draft)

    def _update_provider(
        self, provider_id: str, draft: ProviderDefinitionOptions
    ) -> views.ProviderView:
        current = self._local.models.provider(provider_id)
        if current.provider_type != draft["provider_type"]:
            raise ConfigError("Provider type cannot be changed by editing settings.")
        if draft.get("protocol") is not None and current.protocol != draft.get("protocol"):
            raise ConfigError("Provider protocol cannot be changed by editing settings.")
        options: dict[str, Any] = dict(draft)
        for key in ("provider_type", "protocol", "auth_driver"):
            options.pop(key, None)
        catalog = self._local.models.update_provider(provider_id, **options)
        return next(p for p in catalog.providers if p.provider_id == provider_id)

    async def set_provider_enabled(self, provider_id: str, *, enabled: bool) -> views.ProviderView:
        catalog = await self._write(
            self._local.models.update_provider, provider_id, enabled=enabled
        )
        return next(p for p in catalog.providers if p.provider_id == provider_id)

    async def add_endpoint(
        self, provider_id: str, draft: EndpointChanges
    ) -> views.ProviderEndpointView:
        return await self._write(
            self._local.models.create_endpoint,
            provider_id,
            **draft,
        )

    async def update_endpoint(
        self, provider_id: str, endpoint_id: str, draft: EndpointChanges
    ) -> views.ProviderEndpointView:
        catalog = await self._write(
            self._local.models.update_endpoint,
            provider_id,
            endpoint_id,
            **draft,
        )
        return next(e for e in catalog.endpoints if e.endpoint_id == endpoint_id)

    async def use_endpoint(self, provider_id: str, endpoint_id: str) -> views.ProviderEndpointView:
        catalog = await self._write(self._local.models.use_endpoint, provider_id, endpoint_id)
        return next(e for e in catalog.endpoints if e.endpoint_id == endpoint_id)

    async def permission_configuration(self) -> PermissionConfig:
        return (await self.runtime()).permissions

    async def set_plugin_permission(
        self, plugin_id: str, policy: ToolPolicyOverride | None
    ) -> PermissionConfig:
        return await self._write(
            self._local.execution.update_permissions, plugin_policy=(plugin_id, policy)
        )

    async def tool_settings(
        self,
    ) -> tuple[dict[str, Any], PermissionConfig, tuple[views.MCPServerConfigView, ...]]:
        catalog, permissions, servers = await asyncio.gather(
            self._capabilities(), self.runtime(), self.mcp_configurations()
        )
        return catalog, permissions.permissions, servers

    async def tool_configurations(self) -> tuple[ToolPolicyEntry, ...]:
        return decode.tool_options(await self._capabilities())

    async def set_tool_permission(
        self, tool_name: str | ToolPolicyEntry, policy: ToolPolicyOverride | None
    ) -> ToolPolicyEntry | None:
        if isinstance(tool_name, ToolPolicyEntry):
            current = tool_name
        else:
            matched = next(
                (
                    t
                    for t in await self.tool_configurations()
                    if t.name == tool_name or t.identity == tool_name
                ),
                None,
            )
            if matched is None:
                raise ConfigError(f"tool not found: {tool_name}")
            current = matched
        if current.is_user_mcp:
            raise ConfigError("MCP tool policies must be saved on the owning MCP server.")
        identity = current.identity
        await self._write(self._local.execution.update_permissions, tool_policy=(identity, policy))
        return replace(current, policy_override=policy) if current.available or policy else None

    async def update_tool_execution(self, draft: ToolExecutionUpdate) -> ToolExecutionConfig:
        return await self._write(self._local.execution.update_tool_execution, **draft)

    async def agent_runtime_configuration(self) -> AgentRuntimeConfig:
        return (await to_thread(self._local.agents.snapshot)).runtime

    async def update_agent_runtime(self, draft: AgentRuntimeUpdate) -> AgentRuntimeConfig:
        return (await self._write(self._local.agents.update_runtime_policy, **draft)).runtime

    async def _agent_profiles(self) -> AgentProfiles:
        return AgentProfiles(self._home, await self._capabilities())

    async def agent_definition_catalog(self) -> AgentDefinitionCatalogView:
        return await to_thread((await self._agent_profiles()).list)

    async def agent_definition(self, agent_id: str) -> AgentDefinitionDetail:
        return await to_thread((await self._agent_profiles()).get, agent_id)

    async def agent_definition_tools(self) -> tuple[AgentToolOptionView, ...]:
        return (await self._agent_profiles()).tools

    async def save_agent_definition(
        self,
        agent_id: str | None,
        draft: AgentProfileContent,
    ) -> AgentDefinitionCatalogView:
        return await self._write(
            (await self._agent_profiles()).save,
            agent_id=agent_id,
            name=draft.name,
            description=draft.description,
            system_prompt=draft.system_prompt,
            tool_selection=draft.tool_selection,
            model=draft.model,
            approval_mode=draft.approval_mode,
            unattended=draft.unattended,
        )

    async def set_agent_definition_enabled(
        self, agent_id: str, *, enabled: bool
    ) -> AgentDefinitionCatalogView:
        return await self._write(
            (await self._agent_profiles()).set_enabled,
            agent_id,
            enabled=enabled,
        )

    async def delete_agent_definition(self, agent_id: str) -> AgentDefinitionCatalogView:
        return await self._write((await self._agent_profiles()).delete, agent_id)

    async def mcp_configurations(self) -> tuple[views.MCPServerConfigView, ...]:
        catalog = await to_thread(self._local.mcp.snapshot)
        return tuple(mcp_server_view(server) for server in catalog.servers)

    async def mcp_configuration(self, server_id: str) -> views.MCPServerConfigView:
        return mcp_server_view(await to_thread(self._local.mcp.require, server_id))

    async def check_mcp_server(self, server_id: str) -> tuple[str, MCPConnectionCheckResult]:
        config = await to_thread(self._local.mcp.require, server_id)
        return config.name, await check_mcp_server_connection(config)

    async def skill_catalog(
        self, scope: str | None = None, *, include_disabled: bool = True
    ) -> views.SkillCatalogView:
        query = {"include_disabled": "true" if include_disabled else "false"}
        if (workspace := self._get_workspace()) is not None:
            query["workspace"] = workspace
        if scope is not None:
            query["scope"] = scope
        data = await self._engine().request("GET", "/v1/skills?" + urlencode(query))
        return views.SkillCatalogView.model_validate(data)

    async def set_skill_enabled(
        self, selector: SkillPackageId, *, enabled: bool
    ) -> views.SkillToggleView:
        data = await self._engine().request(
            "PATCH",
            "/v1/skills",
            workspace=self._get_workspace(),
            identity=asdict(selector),
            enabled=enabled,
        )
        self.changed()
        return views.SkillToggleView.model_validate(data)
