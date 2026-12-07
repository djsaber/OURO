from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from ouro.application.configuration.facade import ConfigurationFacade
from ouro.application.configuration.skills import SkillManagement
from ouro.application.context.prompts import PromptContext
from ouro.application.contracts.models import AvailableModel
from ouro.application.models.catalog import available_model, close_runtime_adapters, model_route_key
from ouro.config import (
    AgentDefinitionsConfigManager,
    CompactionConfig,
    CompactionConfigManager,
    PermissionConfigManager,
    PromptConfigManager,
    ProviderConfig,
    ProviderConfigManager,
    ProviderConfigSnapshot,
    ProviderEndpointConfig,
    ProviderRuntimeOptions,
    ProviderTemplateStore,
    QueuedInputConfig,
    QueuedInputConfigManager,
    RunBudgetConfigManager,
    ToolExecutionConfig,
    ToolExecutionConfigManager,
)
from ouro.config.runtime import RuntimeSettingsResolver
from ouro.config.skills import SkillConfigManager
from ouro.core.adapter import RuntimeAdapter
from ouro.core.context import compose_system_prompt
from ouro.core.errors import ConfigError
from ouro.core.run_budget import RunBudgetPolicy
from ouro.core.tools import PermissionMode
from ouro.mcp import MCPConfigStore
from ouro.skills.context import SkillDirectory

AdapterBuilder = Callable[[ProviderRuntimeOptions], RuntimeAdapter]


def build_local_configuration(
    root: str | Path | None = None, *, workspace: str | Path | None = "."
) -> ConfigurationFacade:
    """Assemble local configuration use cases without starting an execution runtime."""
    return ConfigurationFacade(
        provider_templates=ProviderTemplateStore(root),
        providers=ProviderConfigManager(root),
        prompts=PromptConfigManager(root),
        permissions=PermissionConfigManager(root),
        tool_execution=ToolExecutionConfigManager(root),
        queued_inputs=QueuedInputConfigManager(root),
        run_budget=RunBudgetConfigManager(root),
        agents=AgentDefinitionsConfigManager(root),
        compaction=CompactionConfigManager(root),
        mcp=MCPConfigStore(root),
        skills=SkillManagement(
            SkillDirectory(SkillConfigManager(root).root.resolve()),
            Path(workspace).expanduser().resolve() if workspace is not None else None,
        ),
    )


@dataclass(frozen=True)
class RuntimeConfigurationSnapshot:
    provider_options: ProviderRuntimeOptions
    system_prompt: str
    additional_system_prompt: str
    permission_overrides: dict[str, PermissionMode]
    plugin_permission_overrides: dict[str, PermissionMode]
    compaction: CompactionConfig
    tool_execution: ToolExecutionConfig
    run_budget: RunBudgetPolicy
    queued_inputs: QueuedInputConfig


class RuntimeConfigurationResolver:
    """Resolve startup configuration and explicitly refreshable request settings."""

    def __init__(self, root: str | Path | None = None) -> None:
        self._providers = ProviderConfigManager(root)
        self.root = self._providers.root
        self.skills = SkillDirectory(self.root.expanduser().resolve())
        self._prompts = PromptConfigManager(self.root)
        self.settings = RuntimeSettingsResolver(self.root)

    def snapshot(
        self,
        *,
        provider_options: ProviderRuntimeOptions | None = None,
        system_prompt: str | None = None,
    ) -> RuntimeConfigurationSnapshot:
        prompts = self._prompts.snapshot().config
        settings = self.settings.snapshot()
        permissions = settings.permissions
        return RuntimeConfigurationSnapshot(
            provider_options=self._providers.resolve_runtime_options(
                provider_options or ProviderRuntimeOptions()
            ),
            system_prompt=prompts.resolve_system_prompt(system_prompt),
            additional_system_prompt=prompts.additional_system_prompt,
            permission_overrides=permissions.tools,
            plugin_permission_overrides=permissions.plugins,
            compaction=settings.compaction,
            tool_execution=settings.tool_execution,
            run_budget=settings.run_budget,
            queued_inputs=settings.queued_inputs,
        )

    def prompt_context(self, *, system_prompt: str | None = None) -> PromptContext:
        prompts = self._prompts.snapshot().config
        replacement = next((entry for entry in prompts.replacements if entry.enabled), None)
        return PromptContext(
            system_prompt=compose_system_prompt(
                prompts.resolve_system_prompt(system_prompt), prompts.additional_system_prompt
            ),
            source=(
                "override"
                if system_prompt is not None
                else "replacement"
                if replacement
                else "default"
            ),
            revision=prompts.revision,
            replacement_id=(
                replacement.id if replacement is not None and system_prompt is None else None
            ),
            addition_ids=tuple(entry.id for entry in prompts.additions if entry.enabled),
        )

    def model_catalog(
        self,
        default_adapter: RuntimeAdapter,
        *,
        adapter_builder: AdapterBuilder,
        default_overrides: ProviderRuntimeOptions | None = None,
        default_options: ProviderRuntimeOptions | None = None,
    ) -> ConfiguredModelCatalog:
        return ConfiguredModelCatalog(
            self._providers,
            default_adapter,
            adapter_builder=adapter_builder,
            default_overrides=default_overrides,
            default_options=default_options,
        )

    def compaction_provider_options(
        self,
        config: CompactionConfig,
    ) -> ProviderRuntimeOptions | None:
        model = config.model
        if not model.has_configured_route:
            return None
        if model.use_default_model:
            provider_id, endpoint_id = self._providers.require_default_route().split("/", 1)
        else:
            assert model.provider_id is not None
            assert model.endpoint_id is not None
            provider_id, endpoint_id = model.provider_id, model.endpoint_id
        return self._providers.resolve_runtime_options(
            ProviderRuntimeOptions(
                provider_id=provider_id,
                endpoint_id=endpoint_id,
            )
        )

    def default_model_route(self) -> str:
        return self._providers.require_default_route()


def _endpoint_model(provider: ProviderConfig, endpoint: ProviderEndpointConfig) -> AvailableModel:
    return AvailableModel(
        key=f"{provider.provider_id}/{endpoint.endpoint_id}",
        provider_id=provider.provider_id,
        provider_display_name=provider.display_name,
        endpoint_id=endpoint.endpoint_id,
        model_id=endpoint.model_id,
        display_name=endpoint.display_name,
        temperature=endpoint.temperature,
        context_window=endpoint.context_window,
        max_output_tokens=endpoint.max_output_tokens,
        reasoning=endpoint.reasoning.capability,
    )


class ConfiguredModelCatalog:
    """Expose enabled configured endpoints as durable session model routes."""

    def __init__(
        self,
        configs: ProviderConfigManager,
        default_adapter: RuntimeAdapter | None = None,
        *,
        adapter_builder: AdapterBuilder,
        default_overrides: ProviderRuntimeOptions | None = None,
        default_options: ProviderRuntimeOptions | None = None,
    ) -> None:
        self._configs = configs
        self._default_adapter = default_adapter
        self._adapter_builder = adapter_builder
        self._configured_adapters: dict[str, tuple[str, RuntimeAdapter]] = {}
        self._retired_adapters: list[RuntimeAdapter] = []
        self._adapter_lock = Lock()
        self._closed = False
        self._default_overrides = default_overrides or ProviderRuntimeOptions()
        self._default_is_configured = False
        self._default_route_pinned = False
        if default_adapter is None:
            return
        default = default_adapter.model
        provider = configs.get_provider(default.provider_id)
        self._default_is_configured = (
            provider is not None
            and provider.endpoint(default.endpoint_id or default.model_id) is not None
        )
        if default_options is not None:
            self._default_is_configured = (
                default_options.endpoint_id is not None
                and default_options.provider_id == default.provider_id
                and default_options.endpoint_id == (default.endpoint_id or default.model_id)
            )
        if self._default_is_configured:
            options = default_options or self._options_for(
                default.provider_id, default.endpoint_id or default.model_id
            )
            self._configured_adapters[model_route_key(default)] = (
                _options_key(options),
                default_adapter,
            )
        self._default_route_pinned = (
            model_route_key(default_adapter.model) != self._configured_default_route()
        )

    def list_models(self) -> list[AvailableModel]:
        return sorted(
            (
                _endpoint_model(provider, endpoint)
                for provider in self._configs.snapshot(include_builtin=False).providers
                if provider.enabled
                for endpoint in provider.endpoints
            ),
            key=lambda model: model.key,
        )

    def default_model(self) -> AvailableModel:
        """Resolve the default route from current configuration.

        Follows the configured default provider/endpoint route so runtime
        default-route changes apply without a restart. A startup composition
        for a different route stays pinned, and unresolvable configuration
        falls back to the last known startup route.
        """

        if self._default_adapter is None:
            return self.configured_default_model()
        if not self._default_route_pinned:
            route = self._configured_default_route()
            if route is not None:
                try:
                    return self.resolve(route)
                except ConfigError:
                    pass
        return available_model(self._default_adapter.model)

    def configured_default_model(self) -> AvailableModel:
        """Resolve the user-selected system route without startup or Faux fallbacks."""

        return self.resolve(self._configs.require_default_route())

    def _configured_default_route(self) -> str | None:
        try:
            provider = self._configs.default_provider()
        except ConfigError:
            return None
        if provider.default_endpoint is None:
            return None
        return f"{provider.provider_id}/{provider.default_endpoint}"

    def resolve(self, selector: str) -> AvailableModel:
        key = selector.strip()
        if configured := self._configured_endpoint(key):
            _, provider, endpoint = configured
            return _endpoint_model(provider, endpoint)
        if startup := self._startup_for(key):
            return available_model(startup.model)
        raise ConfigError(f"model not found: {selector}")

    def _configured_endpoint(
        self, key: str, *, include_builtin: bool = False
    ) -> tuple[ProviderConfigSnapshot, ProviderConfig, ProviderEndpointConfig] | None:
        if not key:
            raise ConfigError("model selector is required")
        snapshot = self._configs.snapshot(include_builtin=include_builtin)
        provider_id, _, endpoint_id = key.partition("/")
        for provider in snapshot.providers:
            if provider.provider_id == provider_id and provider.enabled and endpoint_id:
                if (endpoint := provider.endpoint(endpoint_id)) is not None:
                    return snapshot, provider, endpoint
        return None

    def _startup_for(self, key: str) -> RuntimeAdapter | None:
        startup = self._default_adapter
        return startup if startup is not None and key == model_route_key(startup.model) else None

    def adapter_for(self, selector: str) -> RuntimeAdapter:
        # Session request preparation can run on different worker threads. Publish
        # a single owned adapter per configuration so no losing build leaks a client.
        with self._adapter_lock:
            if self._closed:
                raise RuntimeError("model catalog is closed")
            return self._adapter_for(selector)

    def _adapter_for(self, selector: str) -> RuntimeAdapter:
        route = selector.strip()
        startup = self._startup_for(route)
        configured = self._configured_endpoint(route, include_builtin=startup is not None)
        if startup is not None and not self._default_is_configured:
            return startup
        if configured is None:
            if startup is not None:
                raise ConfigError(f"model endpoint is unavailable: {route}")
            raise ConfigError(f"model not found: {selector}")
        snapshot, provider, endpoint = configured
        options = self._options_for(provider.provider_id, endpoint.endpoint_id, snapshot)
        key = _options_key(options)
        cached = self._configured_adapters.get(route)
        if cached is not None and cached[0] == key:
            return cached[1]
        adapter = self._adapter_builder(options)
        if cached is not None:
            self._retired_adapters.append(cached[1])
        self._configured_adapters[route] = (key, adapter)
        return adapter

    def _options_for(
        self, provider_id: str, endpoint_id: str, snapshot: ProviderConfigSnapshot | None = None
    ) -> ProviderRuntimeOptions:
        overrides = (
            self._default_overrides
            if self._startup_for(f"{provider_id}/{endpoint_id}") is not None
            else ProviderRuntimeOptions()
        )
        return self._configs.resolve_runtime_options(
            overrides.model_copy(update={"provider_id": provider_id, "endpoint_id": endpoint_id}),
            snapshot=snapshot,
        )

    async def close(self) -> None:
        with self._adapter_lock:
            if self._closed:
                return
            self._closed = True
            adapters = (
                *((self._default_adapter,) if self._default_adapter is not None else ()),
                *(adapter for _, adapter in self._configured_adapters.values()),
                *self._retired_adapters,
            )
            self._configured_adapters.clear()
            self._retired_adapters.clear()
        await close_runtime_adapters(adapters)


def _options_key(options: ProviderRuntimeOptions) -> str:
    return json.dumps(options.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
