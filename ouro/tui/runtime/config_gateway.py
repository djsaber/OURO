"""Local provider, execution, skill and transfer operations."""

import asyncio
from asyncio import to_thread
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AsyncExitStack
from dataclasses import asdict, fields, replace
from functools import cached_property
from pathlib import Path
from typing import Any

from ouro.auth.operations import ProviderAuthService
from ouro.bootstrap import LocalSettings, build_configuration, open_provider_auth
from ouro.config import ProviderConfigManager, QueuedInputConsumptionMode, views
from ouro.config.agent_profiles import (
    AgentDefinitionCatalogView,
    AgentDefinitionDetail,
    AgentProfiles,
    AgentToolOptionView,
)
from ouro.config.models import AvailableModel, ModelCatalog, ModelReasoningState
from ouro.config.prompts import PromptDraft, PromptKind
from ouro.kernel.cancellation import run_blocking
from ouro.kernel.delegation import AgentProfileContent
from ouro.kernel.errors import ConfigError
from ouro.kernel.permissions import ToolPolicyOverride
from ouro.kernel.ports.extensions import SkillPackage
from ouro.kernel.reasoning import ReasoningRequest
from ouro.kernel.session import DEFAULT_MODEL
from ouro.kernel.skill import SkillPackageId
from ouro.serialization.input import (
    InputContent,
    InputFile,
    InputFileReference,
    InputSkillReference,
)
from ouro.skills import SkillDirectory, SkillMetadata
from ouro.skills.activation import resolve_draft_skills, resolve_user_activation
from ouro.skills.management import SkillManagement
from ouro.transfer.service import (
    DataKind,
    DataTransferItem,
    DataTransferRequest,
    DataTransferResult,
    DataTransferService,
)
from ouro.tui.runtime import decoders as decode
from ouro.tui.runtime import models as m


class ConfigGateway:
    """Own local settings, credentials and blocking file operations."""

    def __init__(
        self,
        home: Path,
        settings: LocalSettings | None,
        capabilities: Callable[[], Awaitable[dict[str, Any]]],
        declarations: Callable[[], Awaitable[tuple[SkillPackage, ...]]],
        workspace: Callable[[], str | None],
        changed: Callable[[], None],
    ):
        self._home = home
        self._settings = settings
        self._get_workspace = workspace
        self._capabilities = capabilities
        self._declarations = declarations
        self.changed = changed
        self._auth: ProviderAuthService | None = None
        self._resources = AsyncExitStack()
        self._transfer = DataTransferService(home)

    @cached_property
    def _models(self) -> ModelCatalog:
        if self._settings is None:
            return ModelCatalog(ProviderConfigManager(self._home))
        return ModelCatalog(self._settings.models.providers)

    @property
    def _local(self) -> LocalSettings:
        if self._settings is None:
            raise RuntimeError("Local settings are not open")
        return self._settings

    async def start(self) -> None:
        if self._settings is None:
            self._settings = await to_thread(build_configuration, self._home)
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

    async def reasoning(self, route: str | None, request: ReasoningRequest) -> ModelReasoningState:
        return await to_thread(self._models.model_reasoning, route, request)

    async def _skill_directory(self) -> SkillDirectory:
        return SkillDirectory(self._home).with_declarations(await self._declarations())

    async def skill_invocation_options(self) -> tuple[SkillMetadata, ...]:
        directory = await self._skill_directory()
        _, catalog = await to_thread(
            directory.inspect, self._get_workspace(), include_disabled=False
        )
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
        workspace = self._get_workspace()
        directory = await self._skill_directory()
        return await run_blocking(resolve_draft_skills, directory, workspace, draft)

    async def models(self) -> tuple[AvailableModel, ...]:
        return await to_thread(self._models.available_models)

    async def default_model(self) -> AvailableModel:
        return await to_thread(self._models.current_model)

    async def configured_default_model(self) -> AvailableModel | None:
        try:
            return await to_thread(self._models.configured_default_model)
        except ConfigError:
            return None

    async def provider_catalog(self) -> views.ProviderCatalogView:
        return await to_thread(self._local.models.provider_catalog)

    def provider_auth(self) -> ProviderAuthService:
        if self._auth is None:
            raise ConfigError("Sign-in settings are unavailable here.")
        return self._auth

    async def provider_templates(self) -> tuple[views.ProviderTemplateView, ...]:
        catalog = await to_thread(self._local.models.provider_template_catalog)
        return tuple(catalog.templates)

    async def add_provider(self, draft: m.TuiProviderConfiguration) -> views.ProviderView:
        catalog = await self._write(self._local.models.add_provider, **asdict(draft))
        return next(p for p in catalog.providers if p.provider_id == catalog.changed_provider_id)

    async def update_provider(
        self, provider_id: str, draft: m.TuiProviderConfiguration
    ) -> views.ProviderView:
        return await self._write(self._update_provider, provider_id, draft)

    async def reset_provider(self, provider_id: str) -> views.ProviderCatalogView:
        return await self._write(self._local.models.reset_provider, provider_id)

    def _update_provider(
        self, provider_id: str, draft: m.TuiProviderConfiguration
    ) -> views.ProviderView:
        current = self._local.models.provider(provider_id)
        if current.provider_type != draft.provider_type:
            raise ConfigError("Provider type cannot be changed by editing settings.")
        if draft.protocol is not None and current.protocol != draft.protocol:
            raise ConfigError("Provider protocol cannot be changed by editing settings.")
        options = asdict(draft)
        for key in ("provider_type", "protocol", "auth_driver"):
            del options[key]
        catalog = self._local.models.update_provider(provider_id, **options)
        return next(p for p in catalog.providers if p.provider_id == provider_id)

    async def set_provider_enabled(self, provider_id: str, *, enabled: bool) -> views.ProviderView:
        catalog = await self._write(
            self._local.models.update_provider, provider_id, enabled=enabled
        )
        return next(p for p in catalog.providers if p.provider_id == provider_id)

    async def remove_provider(self, provider_id: str) -> None:
        await self._write(self._local.models.remove_provider, provider_id)

    async def provider_endpoints(self, provider_id: str) -> views.ProviderEndpointCatalogView:
        return await to_thread(self._local.models.endpoint_catalog, provider_id)

    async def add_endpoint(
        self, provider_id: str, draft: m.TuiEndpointConfiguration
    ) -> views.ProviderEndpointView:
        return await self._write(
            self._local.models.create_endpoint,
            provider_id,
            model=draft.model_id,
            **decode.endpoint_options(draft),
        )

    async def update_endpoint(
        self, provider_id: str, endpoint_id: str, draft: m.TuiEndpointConfiguration
    ) -> views.ProviderEndpointView:
        catalog = await self._write(
            self._local.models.update_endpoint,
            provider_id,
            endpoint_id,
            model_id=draft.model_id,
            **decode.endpoint_options(draft),
        )
        return next(e for e in catalog.endpoints if e.endpoint_id == endpoint_id)

    async def use_endpoint(self, provider_id: str, endpoint_id: str) -> views.ProviderEndpointView:
        catalog = await self._write(self._local.models.use_endpoint, provider_id, endpoint_id)
        return next(e for e in catalog.endpoints if e.endpoint_id == endpoint_id)

    async def remove_endpoint(self, provider_id: str, endpoint_id: str) -> None:
        await self._write(self._local.models.remove_endpoint, provider_id, endpoint_id)

    async def permission_configuration(self) -> views.PermissionConfigView:
        return await to_thread(self._local.execution.permission_config)

    async def set_approval_reviewer(
        self,
        reviewer_id: str | None = None,
        *,
        timeout_seconds: float | None = None,
    ) -> views.PermissionConfigView:
        return await self._write(
            self._local.execution.set_approval_reviewer,
            reviewer_id,
            timeout_seconds=timeout_seconds,
        )

    async def set_plugin_permission(
        self, plugin_id: str, policy: ToolPolicyOverride | None
    ) -> views.PermissionConfigView:
        if policy is None:
            return await self._write(self._local.execution.clear_plugin_permission, plugin_id)
        return await self._write(self._local.execution.set_plugin_permission, plugin_id, policy)

    async def tool_settings(
        self,
    ) -> tuple[dict[str, Any], views.PermissionConfigView, tuple[views.MCPServerConfigView, ...]]:
        catalog, permissions, servers = await asyncio.gather(
            self._capabilities(), self.permission_configuration(), self.mcp_configurations()
        )
        return catalog, permissions, servers

    async def tool_configurations(self) -> tuple[m.TuiToolConfiguration, ...]:
        return decode.tool_options(*await self.tool_settings())

    async def set_tool_permission(
        self, tool_name: str | m.TuiToolConfiguration, policy: ToolPolicyOverride | None
    ) -> m.TuiToolConfiguration | None:
        if isinstance(tool_name, m.TuiToolConfiguration):
            current = tool_name
        else:
            matched = next(
                (
                    t
                    for t in await self.tool_configurations()
                    if t.name == tool_name or t.canonical_identity == tool_name
                ),
                None,
            )
            if matched is None:
                raise ConfigError(f"tool not found: {tool_name}")
            current = matched
        if current.is_user_mcp:
            raise ConfigError("MCP tool policies must be saved on the owning MCP server.")
        identity = current.canonical_identity
        if policy is None:
            await self._write(self._local.execution.clear_tool_permission, identity)
        else:
            await self._write(self._local.execution.set_tool_permission, identity, policy)
        return replace(current, policy_override=policy) if current.available or policy else None

    async def tool_execution_configuration(self) -> views.ToolExecutionConfigView:
        return await to_thread(self._local.execution.tool_execution_config)

    async def prompt_configuration(self) -> views.SystemPromptConfigView:
        return await to_thread(self._local.execution.system_prompt)

    async def save_prompt(
        self,
        kind: PromptKind,
        draft: PromptDraft,
        *,
        entry_id: str | None = None,
    ) -> views.SystemPromptConfigView:
        return await self._write(
            self._local.execution.save_prompt,
            kind,
            draft,
            entry_id=entry_id,
        )

    async def remove_prompt(self, kind: PromptKind, entry_id: str) -> views.SystemPromptConfigView:
        return await self._write(self._local.execution.remove_prompt, kind, entry_id)

    async def set_prompt_enabled(
        self, kind: PromptKind, entry_id: str, enabled: bool
    ) -> views.SystemPromptConfigView:
        return await self._write(self._local.execution.set_prompt_enabled, kind, entry_id, enabled)

    async def move_prompt(
        self, kind: PromptKind, entry_id: str, position: int
    ) -> views.SystemPromptConfigView:
        return await self._write(self._local.execution.move_prompt, kind, entry_id, position)

    async def update_tool_execution(
        self, draft: m.TuiToolExecutionConfiguration
    ) -> views.ToolExecutionConfigView:
        return await self._write(self._local.execution.update_tool_execution, **asdict(draft))

    async def agent_runtime_configuration(self) -> views.AgentRuntimeConfigView:
        return await to_thread(self._local.execution.agent_runtime_config)

    async def update_agent_runtime(
        self, draft: m.TuiAgentRuntimeConfiguration
    ) -> views.AgentRuntimeConfigView:
        return await self._write(self._local.execution.update_agent_runtime, **asdict(draft))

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
        return await to_thread(lambda: tuple(self._local.mcp.mcp_catalog().servers))

    async def mcp_configuration(self, server_id: str) -> views.MCPServerConfigView:
        return await to_thread(self._local.mcp.mcp_server, server_id)

    async def check_mcp_server(self, server_id: str) -> views.MCPConnectionCheckView:
        return await self._local.mcp.check_mcp_server(server_id)

    async def transfer_data(self, request: DataTransferRequest) -> DataTransferResult:
        return await self._write(self._transfer.transfer, request)

    async def data_archive_kind(self, path: Path) -> DataKind:
        return await to_thread(self._transfer.archive_kind, path)

    async def data_transfer_items(
        self, request: DataTransferRequest
    ) -> tuple[DataTransferItem, ...]:
        return await to_thread(self._transfer.selection_items, request)

    async def skill_catalog(self, scope: str | None = None) -> views.SkillCatalogView:
        management = SkillManagement(await self._skill_directory(), self._get_workspace())
        return await to_thread(management.catalog, scope=scope, include_disabled=True)

    async def skill_policy(self) -> views.SkillLoadingView:
        return await to_thread(self._local.skills.loading)

    async def update_skill_discovery(
        self,
        *,
        domains: Mapping[str, bool] | None = None,
        granularities: Mapping[str, bool] | None = None,
    ) -> views.SkillLoadingView:
        return await self._write(
            self._local.skills.loading, domains=domains, granularities=granularities
        )

    async def set_skill_enabled(
        self, selector: SkillPackageId, *, enabled: bool
    ) -> views.SkillToggleView:
        management = SkillManagement(await self._skill_directory(), self._get_workspace())
        return await self._write(management.set_enabled, selector, enabled=enabled)

    async def compaction_configuration(self) -> views.CompactionConfigView:
        return await to_thread(self._local.execution.compaction_config)

    async def set_auto_compaction(self, enabled: bool) -> None:
        await self._write(self._local.execution.set_auto_compaction, enabled)

    async def queued_input_configuration(self) -> views.QueuedInputConfigView:
        return await to_thread(self._local.execution.queued_input_config)

    async def update_queued_input_consumption(
        self, consumption_mode: QueuedInputConsumptionMode
    ) -> views.QueuedInputConfigView:
        return await self._write(
            self._local.execution.update_queued_inputs, consumption_mode=consumption_mode
        )

    async def save_compaction_configuration(
        self, draft: m.TuiCompactionConfiguration
    ) -> views.CompactionConfigView:
        provider_id: str | None = None
        endpoint_id: str | None = None
        if draft.model_key is not None and draft.model_key != DEFAULT_MODEL:
            provider_id, separator, endpoint_id = draft.model_key.partition("/")
            if not separator or not provider_id or not endpoint_id:
                raise ConfigError("Choose an available model for conversation compaction.")
            await self.resolve_model(draft.model_key)
        return await self._write(
            self._local.execution.save_compaction,
            views.CompactionConfigInput(
                provider_id=provider_id,
                endpoint_id=endpoint_id,
                use_default_model=draft.model_key == DEFAULT_MODEL,
                **{f.name: getattr(draft, f.name) for f in fields(draft) if f.name != "model_key"},
            ),
        )

    async def activation_blocks(
        self, skills: tuple[InputSkillReference, ...]
    ) -> list[dict[str, Any]]:
        directory = await self._skill_directory()
        workspace = self._get_workspace()

        def activate() -> list[dict[str, Any]]:
            _, catalog = directory.inspect(workspace, include_disabled=True)
            return [
                resolve_user_activation(catalog, skill).model_dump(mode="json") for skill in skills
            ]

        return await to_thread(activate)
