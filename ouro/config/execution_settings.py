from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Unpack

from ouro.config import (
    AgentDefinitionsConfigManager,
    AgentRuntimeConfig,
    CompactionConfig,
    CompactionConfigManager,
    CompactionModelConfig,
    PermissionConfigManager,
    PromptConfigManager,
    ProviderConfigManager,
    QueuedInputConfigManager,
    QueuedInputConsumptionMode,
    RunBudgetConfigManager,
    ToolExecutionConfigManager,
)
from ouro.config.compaction import CompactionRequestChanges
from ouro.config.presentation import (
    compaction_view,
    configuration_change,
    permission_view,
    queued_input_view,
    run_budget_view,
    tool_execution_view,
)
from ouro.config.prompts import PromptConfigSnapshot, PromptDraft, PromptKind
from ouro.config.views import (
    AgentRuntimeConfigView,
    CompactionConfigInput,
    CompactionConfigView,
    ConfigurationChange,
    PermissionConfigView,
    QueuedInputConfigView,
    RunBudgetConfigView,
    SystemPromptConfigView,
    ToolExecutionConfigView,
)
from ouro.kernel.context import CompactionPolicy, ContextBudget, compose_system_prompt
from ouro.kernel.delegation import ExecutionMode
from ouro.kernel.errors import ConfigError
from ouro.kernel.permissions import PermissionMode
from ouro.kernel.reasoning import resolve_reasoning
from ouro.kernel.tool import ToolExecutionMode


@dataclass(frozen=True)
class ExecutionSettings:
    providers: ProviderConfigManager
    prompts: PromptConfigManager
    permissions: PermissionConfigManager
    tool_execution: ToolExecutionConfigManager
    queued_inputs: QueuedInputConfigManager
    run_budget: RunBudgetConfigManager
    agents: AgentDefinitionsConfigManager
    compaction: CompactionConfigManager

    def system_prompt(
        self,
        *,
        change: ConfigurationChange | None = None,
    ) -> SystemPromptConfigView:
        snapshot = self.prompts.snapshot()
        return self._prompt_view(snapshot, change=change)

    @staticmethod
    def _prompt_view(
        snapshot: PromptConfigSnapshot, *, change: ConfigurationChange | None = None
    ) -> SystemPromptConfigView:
        config = snapshot.config
        base = config.resolve_system_prompt()
        additional = config.additional_system_prompt
        return SystemPromptConfigView(
            config_path=str(snapshot.config_path),
            config=config,
            effective_system_prompt=compose_system_prompt(base, additional),
            change=change,
        )

    def save_prompt(
        self,
        kind: PromptKind,
        draft: PromptDraft,
        *,
        entry_id: str | None = None,
        expected_revision: int,
    ) -> SystemPromptConfigView:
        snapshot = self.prompts.save_entry(
            kind, draft, entry_id=entry_id, expected_revision=expected_revision
        )
        return self._prompt_view(
            snapshot, change=configuration_change("prompts", "saved", "next_request")
        )

    def remove_prompt(
        self, kind: PromptKind, entry_id: str, *, expected_revision: int
    ) -> SystemPromptConfigView:
        snapshot = self.prompts.remove_entry(kind, entry_id, expected_revision=expected_revision)
        return self._prompt_view(
            snapshot, change=configuration_change("prompts", "removed", "next_request")
        )

    def set_prompt_enabled(
        self, kind: PromptKind, entry_id: str, enabled: bool, *, expected_revision: int
    ) -> SystemPromptConfigView:
        snapshot = self.prompts.set_enabled(
            kind, entry_id, enabled, expected_revision=expected_revision
        )
        return self._prompt_view(
            snapshot, change=configuration_change("prompts", "saved", "next_request")
        )

    def move_prompt(
        self, kind: PromptKind, entry_id: str, position: int, *, expected_revision: int
    ) -> SystemPromptConfigView:
        snapshot = self.prompts.move_entry(
            kind, entry_id, position, expected_revision=expected_revision
        )
        return self._prompt_view(
            snapshot, change=configuration_change("prompts", "reordered", "next_request")
        )

    def permission_config(
        self,
        *,
        change: ConfigurationChange | None = None,
    ) -> PermissionConfigView:
        return permission_view(self.permissions.snapshot(), change)

    def set_tool_permission(self, tool_name: str, mode: PermissionMode) -> PermissionConfigView:
        saved = self.permissions.set_tool_mode(tool_name, mode)
        return permission_view(
            saved, configuration_change("permissions", "tool_mode_saved", "next_request")
        )

    def clear_tool_permission(self, tool_name: str) -> PermissionConfigView:
        saved = self.permissions.clear_tool_mode(tool_name)
        return permission_view(
            saved, configuration_change("permissions", "tool_mode_cleared", "next_request")
        )

    def set_plugin_permission(self, plugin_id: str, mode: PermissionMode) -> PermissionConfigView:
        saved = self.permissions.set_plugin_mode(plugin_id, mode)
        return permission_view(
            saved, configuration_change("permissions", "plugin_mode_saved", "next_request")
        )

    def clear_plugin_permission(self, plugin_id: str) -> PermissionConfigView:
        saved = self.permissions.clear_plugin_mode(plugin_id)
        return permission_view(
            saved, configuration_change("permissions", "plugin_mode_cleared", "next_request")
        )

    def tool_execution_config(
        self,
        *,
        change: ConfigurationChange | None = None,
    ) -> ToolExecutionConfigView:
        return tool_execution_view(
            self.tool_execution.snapshot(), self.tool_execution.file.path, change
        )

    def update_tool_execution(
        self,
        *,
        mode: ToolExecutionMode | None = None,
        max_concurrency: int | None = None,
        max_output_chars: int | None = None,
        ptc_enabled: bool | None = None,
        ptc_tools: dict[str, bool | None] | None = None,
    ) -> ToolExecutionConfigView:
        saved = self.tool_execution.update(
            mode=mode,
            max_concurrency=max_concurrency,
            max_output_chars=max_output_chars,
            ptc_enabled=ptc_enabled,
            ptc_tools=ptc_tools,
        )
        return tool_execution_view(
            saved,
            self.tool_execution.file.path,
            configuration_change("tool_execution", "updated", "next_request"),
        )

    def queued_input_config(
        self,
        *,
        change: ConfigurationChange | None = None,
    ) -> QueuedInputConfigView:
        return queued_input_view(
            self.queued_inputs.snapshot(), self.queued_inputs.file.path, change
        )

    def update_queued_inputs(
        self,
        *,
        consumption_mode: QueuedInputConsumptionMode,
    ) -> QueuedInputConfigView:
        saved = self.queued_inputs.update(consumption_mode=consumption_mode)
        return queued_input_view(
            saved,
            self.queued_inputs.file.path,
            configuration_change("queued_inputs", "updated", "next_request"),
        )

    def run_budget_config(
        self,
        *,
        change: ConfigurationChange | None = None,
    ) -> RunBudgetConfigView:
        return run_budget_view(self.run_budget.snapshot(), self.run_budget.file.path, change)

    def update_run_budget(
        self,
        *,
        max_model_rounds: int | None = None,
        max_input_tokens: int | None = None,
        max_output_tokens: int | None = None,
        max_elapsed_seconds: float | None = None,
        clear: bool = False,
    ) -> RunBudgetConfigView:
        saved = self.run_budget.update(
            max_model_rounds=max_model_rounds,
            max_input_tokens=max_input_tokens,
            max_output_tokens=max_output_tokens,
            max_elapsed_seconds=max_elapsed_seconds,
            clear=clear,
        )
        return run_budget_view(
            saved,
            self.run_budget.file.path,
            configuration_change("run_budget", "updated", "next_request"),
        )

    def agent_runtime_config(
        self,
        *,
        change: ConfigurationChange | None = None,
    ) -> AgentRuntimeConfigView:
        snapshot = self.agents.snapshot()
        return AgentRuntimeConfigView(
            config_path=str(self.agents.file.path),
            revision=snapshot.revision,
            **snapshot.runtime.model_dump(),
            change=change,
        )

    def update_agent_runtime(
        self,
        *,
        expected_revision: int,
        allowed_agent_id_patterns: tuple[str, ...] | None = None,
        allowed_model_patterns: tuple[str, ...] | None = None,
        allowed_execution_modes: tuple[ExecutionMode, ...] | None = None,
        allow_write: bool | None = None,
        allow_mcp: bool | None = None,
    ) -> AgentRuntimeConfigView:
        current = self.agents.snapshot()
        policy = current.runtime.spawn_policy
        policy_updates = {
            name: value
            for name, value in (
                ("allowed_agent_id_patterns", allowed_agent_id_patterns),
                ("allowed_model_patterns", allowed_model_patterns),
                ("allowed_execution_modes", allowed_execution_modes),
                ("allow_write", allow_write),
                ("allow_mcp", allow_mcp),
            )
            if value is not None
        }
        try:
            runtime = AgentRuntimeConfig.model_validate(
                {"spawn_policy": asdict(policy) | policy_updates}
            )
        except ValueError as exc:
            raise ConfigError(f"invalid Agent runtime config: {exc}") from exc
        self.agents.update_runtime(runtime, expected_revision=expected_revision)
        return self.agent_runtime_config(
            change=configuration_change("agents", "runtime_updated", "next_runtime")
        )

    def compaction_config(
        self,
        *,
        change: ConfigurationChange | None = None,
    ) -> CompactionConfigView:
        return compaction_view(
            self.compaction.snapshot(),
            config_path=self.compaction.file.path,
            change=change,
        )

    def update_compaction_model(
        self,
        *,
        provider_id: str | None = None,
        endpoint_id: str | None = None,
        use_runtime_endpoint: bool = False,
        use_default_model: bool = False,
        clear: bool = False,
        **request: Unpack[CompactionRequestChanges],
    ) -> CompactionConfigView:
        config = self.compaction.update_model(
            provider_id=provider_id,
            endpoint_id=endpoint_id,
            use_runtime_endpoint=use_runtime_endpoint,
            use_default_model=use_default_model,
            clear=clear,
            **request,
            validate=self._validate_compaction_model_capabilities,
        )
        return compaction_view(
            config,
            config_path=self.compaction.file.path,
            change=configuration_change("compaction", "model_updated", "next_request"),
        )

    def save_compaction(self, draft: CompactionConfigInput) -> CompactionConfigView:
        """Atomically replace the complete compaction policy and model configuration."""

        try:
            config = CompactionConfig(
                strategy_id=draft.strategy_id,
                fallback_strategy_id=draft.fallback_strategy_id,
                policy=CompactionPolicy(
                    auto_enabled=draft.auto_enabled,
                    trigger_ratio=draft.trigger_ratio,
                    target_ratio=draft.target_ratio,
                ),
                model=CompactionModelConfig(
                    provider_id=draft.provider_id,
                    endpoint_id=draft.endpoint_id,
                    use_default_model=draft.use_default_model,
                    temperature=draft.temperature,
                    max_output_tokens=draft.max_output_tokens,
                    reasoning=draft.reasoning,
                ),
            )
            self._validate_compaction_model_capabilities(config.model)
        except ValueError as exc:
            raise ConfigError(f"invalid compaction config: {exc}") from exc
        saved = self.compaction.save(config)
        return compaction_view(
            saved,
            config_path=self.compaction.file.path,
            change=configuration_change("compaction", "updated", "next_request"),
        )

    def _validate_compaction_model_capabilities(self, model: CompactionModelConfig) -> None:
        if model.use_default_model:
            provider_id, endpoint_id = self.providers.require_default_route().split("/", 1)
        elif model.has_dedicated_endpoint:
            assert model.provider_id is not None
            assert model.endpoint_id is not None
            provider_id, endpoint_id = model.provider_id, model.endpoint_id
        else:
            return
        endpoint = self.providers.get_endpoint(provider_id, endpoint_id)
        if endpoint is None:
            return
        try:
            ContextBudget(
                context_window=endpoint.context_window, max_output_tokens=model.max_output_tokens
            )
        except ValueError as exc:
            raise ConfigError(f"invalid compaction request budget: {exc}") from exc
        if model.reasoning is None:
            return
        try:
            resolve_reasoning(endpoint.reasoning.capability, model.reasoning)
        except ValueError as exc:
            raise ConfigError(f"invalid compaction reasoning override: {exc}") from exc
