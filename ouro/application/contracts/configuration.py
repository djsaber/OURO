from __future__ import annotations

from typing import Any, Literal, Required

from pydantic import ConfigDict, Field, computed_field

from ouro.application.contracts.base import ApplicationDTO, Diagnostic
from ouro.config.endpoints import SystemPromptMessageRole
from ouro.config.prompts import PromptConfig
from ouro.config.provider_models import (
    ProviderConnectionOptions,
    ProviderProtocol,
    ProviderTemplateOrigin,
    ProviderType,
)
from ouro.config.reasoning import EndpointReasoningConfig
from ouro.core.agents import AgentSpawnPolicy
from ouro.core.provider import ProviderRetryPolicy
from ouro.core.reasoning import ReasoningRequest
from ouro.core.tool_batches import ToolExecutionMode
from ouro.core.tools import PermissionMode, ToolEffect

ConfigurationSection = Literal[
    "providers",
    "prompts",
    "permissions",
    "tool_execution",
    "queued_inputs",
    "run_budget",
    "compaction",
    "skills",
    "mcp",
    "agents",
]
ConfigurationEffectiveFrom = Literal["next_request", "next_runtime"]
CredentialState = Literal["not_required", "configured", "missing", "managed"]
MCPConnectionStatus = Literal[
    "configured",
    "starting",
    "connected",
    "reconnecting",
    "failed",
    "stopping",
    "stopped",
    "disabled",
]
MCPTransportInput = Literal["stdio", "http", "sse"]
SkillInstallScopeInput = Literal["user", "workspace"]


class ProviderEditOptions(ProviderConnectionOptions, total=False):
    timeout: float | None
    retry_policy: ProviderRetryPolicy | None
    retry_max_attempts: int | None
    retry_initial_backoff_seconds: float | None
    retry_max_backoff_seconds: float | None
    retry_backoff_multiplier: float | None


class ProviderDefinitionOptions(ProviderEditOptions, total=False):
    display_name: Required[str]
    provider_type: Required[ProviderType]
    protocol: ProviderProtocol | None
    auth_driver: str | None
    model: str | None
    enabled: bool
    make_default: bool


class ConfigurationChange(ApplicationDTO):
    section: ConfigurationSection
    action: str
    effective_from: ConfigurationEffectiveFrom
    diagnostics: list[Diagnostic] = Field(default_factory=list)


class CredentialStatus(ApplicationDTO):
    reference: str
    state: CredentialState
    configured: bool

    @computed_field  # type: ignore[prop-decorator]
    @property
    def available(self) -> bool | None:
        if self.state == "managed":
            return None
        return self.state in {"not_required", "configured"}


class ProviderEndpointView(ApplicationDTO):
    endpoint_id: str
    display_name: str | None = None
    model_id: str
    base_url: str | None = None
    api_path: str | None = None
    temperature: float | None = None
    context_window: int
    max_output_tokens: int | None = None
    supports_tools: bool
    supports_image_input: bool
    supports_audio_input: bool
    supports_video_input: bool
    supports_inline_system_messages: bool
    system_prompt_message_role: SystemPromptMessageRole | None = None
    supports_streaming: bool
    supports_structured_output: bool
    reasoning_text_field: Literal["reasoning_content", "reasoning"] | None = None
    reasoning: EndpointReasoningConfig = Field(default_factory=EndpointReasoningConfig)
    request_options: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)
    default: bool = False


class ProviderView(ApplicationDTO):
    provider_id: str
    display_name: str
    provider_type: ProviderType
    protocol: ProviderProtocol
    auth_driver: str = "static"
    notice: str | None = None
    credential: CredentialStatus
    enabled: bool
    timeout: float
    retry_policy: ProviderRetryPolicy
    base_url: str | None = None
    api_path: str | None = None
    headers: dict[str, dict[str, str]] = Field(default_factory=dict)
    provider_options: dict[str, Any] = Field(default_factory=dict)
    default: bool = False
    default_endpoint: str | None = None
    endpoints: list[ProviderEndpointView] = Field(default_factory=list)
    template_id: str | None = None
    template_origin: ProviderTemplateOrigin | None = None
    template_revision: int | None = None

    @property
    def endpoint_count(self) -> int:
        return len(self.endpoints)


class ProviderTemplateUpdateView(ApplicationDTO):
    template_id: str
    from_revision: int
    to_revision: int
    changed: bool = False
    added_endpoints: list[str] = Field(default_factory=list)
    updated_endpoints: list[str] = Field(default_factory=list)
    removed_endpoints: list[str] = Field(default_factory=list)
    preserved_endpoints: list[str] = Field(default_factory=list)
    conflicted_endpoints: list[str] = Field(default_factory=list)
    updated_fields: list[str] = Field(default_factory=list)
    preserved_fields: list[str] = Field(default_factory=list)


class ProviderCatalogView(ApplicationDTO):
    config_path: str
    default_provider_id: str | None = None
    changed_provider_id: str | None = None
    providers: list[ProviderView] = Field(default_factory=list)
    change: ConfigurationChange | None = None
    template_update: ProviderTemplateUpdateView | None = None


class ProviderEndpointCatalogView(ApplicationDTO):
    provider_id: str
    provider_display_name: str
    default_endpoint: str | None = None
    changed_endpoint_id: str | None = None
    endpoints: list[ProviderEndpointView] = Field(default_factory=list)
    change: ConfigurationChange | None = None


class ProviderTemplateView(ApplicationDTO):
    template_id: str
    display_name: str
    description: str
    provider_type: ProviderType
    protocol: ProviderProtocol
    auth_driver: str = "static"
    notice: str | None = None
    credential_env: str | None = None
    base_url: str
    api_path: str
    headers: dict[str, dict[str, str]] = Field(default_factory=dict)
    default_endpoint: str
    endpoints: list[ProviderEndpointView] = Field(default_factory=list)
    documentation_url: str
    verified_on: str
    deprecated: bool = False

    @property
    def endpoint_count(self) -> int:
        return len(self.endpoints)


class ProviderTemplateCatalogView(ApplicationDTO):
    templates: list[ProviderTemplateView] = Field(default_factory=list)
    notices: list[str] = Field(default_factory=list)


class SystemPromptConfigView(ApplicationDTO):
    config_path: str
    config: PromptConfig
    effective_system_prompt: str
    change: ConfigurationChange | None = None


class PermissionConfigView(ApplicationDTO):
    config_path: str
    tools: dict[str, PermissionMode] = Field(default_factory=dict)
    plugins: dict[str, PermissionMode] = Field(default_factory=dict)
    change: ConfigurationChange | None = None


class ToolExecutionConfigView(ApplicationDTO):
    config_path: str
    mode: ToolExecutionMode
    max_concurrency: int
    max_output_chars: int
    change: ConfigurationChange | None = None


class QueuedInputConfigView(ApplicationDTO):
    config_path: str
    consumption_mode: Literal["one_by_one", "all_at_once"]
    change: ConfigurationChange | None = None


class RunBudgetConfigView(ApplicationDTO):
    config_path: str
    max_model_rounds: int | None = None
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    max_elapsed_seconds: float | None = None
    change: ConfigurationChange | None = None


class AgentRuntimeConfigView(ApplicationDTO):
    config_path: str
    revision: int
    spawn_policy: AgentSpawnPolicy
    change: ConfigurationChange | None = None


class CompactionModelConfigView(ApplicationDTO):
    provider_id: str | None = None
    endpoint_id: str | None = None
    use_default_model: bool = False
    temperature: float | None = None
    max_output_tokens: int | None = None
    reasoning: ReasoningRequest | None = None

    @property
    def has_dedicated_endpoint(self) -> bool:
        return self.provider_id is not None and self.endpoint_id is not None

    @property
    def has_configured_route(self) -> bool:
        return self.use_default_model or self.has_dedicated_endpoint


class CompactionConfigView(ApplicationDTO):
    config_path: str
    strategy_id: str
    fallback_strategy_id: str | None = None
    policy: dict[str, Any] = Field(default_factory=dict)
    model: CompactionModelConfigView
    change: ConfigurationChange | None = None


class CompactionConfigInput(ApplicationDTO):
    """Complete Host-neutral replacement for durable compaction options."""

    strategy_id: str
    fallback_strategy_id: str | None = None
    auto_enabled: bool = True
    trigger_ratio: float
    target_ratio: float
    provider_id: str | None = None
    endpoint_id: str | None = None
    use_default_model: bool = False
    temperature: float | None = None
    max_output_tokens: int | None = None
    reasoning: ReasoningRequest | None = None


class MCPServerConfigView(ApplicationDTO):
    server_id: str = Field(exclude=True)
    name: str
    transport: Literal["stdio", "http", "sse"]
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    inherit_env: list[str] = Field(default_factory=list)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    credential_refs: dict[str, str] = Field(default_factory=dict)
    enabled: bool
    auto_start: bool
    auto_reconnect: bool
    max_reconnect_attempts: int
    reconnect_backoff_seconds: float
    timeout_seconds: float
    health_check_interval_seconds: float
    permission_mode: PermissionMode
    tool_effect_overrides: dict[str, Literal["read_only", "state_changing", "unknown"]] = Field(
        default_factory=dict
    )


class MCPServerConfigInput(ApplicationDTO):
    """Host-neutral partial command for one canonical MCP server configuration."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str | None = None
    transport: MCPTransportInput | None = None
    command: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None
    inherit_env: list[str] | None = None
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] | None = None
    credential_refs: dict[str, str] | None = None
    enabled: bool | None = None
    auto_start: bool | None = None
    auto_reconnect: bool | None = None
    max_reconnect_attempts: int | None = None
    reconnect_backoff_seconds: float | None = None
    timeout_seconds: float | None = None
    health_check_interval_seconds: float | None = None
    permission_mode: PermissionMode | None = None
    tool_effect_overrides: dict[str, ToolEffect] | None = None


class MCPRuntimeServerView(ApplicationDTO):
    server_id: str = Field(exclude=True)
    name: str
    transport: MCPTransportInput
    status: MCPConnectionStatus
    tool_count: int = 0
    error: str | None = None


class MCPConfigCatalogView(ApplicationDTO):
    config_path: str
    servers: list[MCPServerConfigView] = Field(default_factory=list)
    change: ConfigurationChange | None = None


class MCPConnectionCheckView(ApplicationDTO):
    ok: bool
    status: MCPConnectionStatus
    server: MCPServerConfigView
    server_info: dict[str, Any] | None = None
    tool_names: tuple[str, ...] = ()
    error: str | None = None
    diagnostics: tuple[Diagnostic, ...] = ()


class ManagedSkillView(ApplicationDTO):
    name: str
    source: str
    scope: Literal["user", "workspace"]
    target: str
    selector: str | None = None
    ref: str | None = None


class SkillSourcePolicyView(ApplicationDTO):
    source_id: str
    origin: str
    scope: Literal["user", "workspace"]
    enabled: bool


class SkillPolicyView(ApplicationDTO):
    config_path: str
    enabled: bool
    disabled: list[str] = Field(default_factory=list)
    disabled_sources: list[str] = Field(default_factory=list)
    sources: list[SkillSourcePolicyView] = Field(default_factory=list)
    paths: list[dict[str, str | bool]] = Field(default_factory=list)
    max_depth: int
    max_directories: int
    installed: list[ManagedSkillView] = Field(default_factory=list)
    change: ConfigurationChange | None = None


class SkillRootView(ApplicationDTO):
    path: str
    source: Literal["user", "workspace", "plugin"]
    source_id: str
    origin: str
    enabled: bool
    exists: bool


class SkillDiagnosticView(ApplicationDTO):
    level: Literal["warning", "error"]
    code: str
    message: str
    path: str


class SkillView(ApplicationDTO):
    name: str
    description: str
    location: str
    source: Literal["user", "workspace", "plugin"]
    origin: str
    enabled: bool
    managed: bool = False
    install: ManagedSkillView | None = None
    license: str | None = None
    compatibility: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    allowed_tools: str | None = None
    user_invocable: bool = True
    disable_model_invocation: bool = False
    argument_hint: str | None = None
    extensions: dict[str, Any] = Field(default_factory=dict)


class LoadedSkillView(ApplicationDTO):
    skill: SkillView
    content: str
    resources: list[str] = Field(default_factory=list)


class SkillCatalogView(ApplicationDTO):
    roots: list[SkillRootView] = Field(default_factory=list)
    skills: list[SkillView] = Field(default_factory=list)
    diagnostics: list[SkillDiagnosticView] = Field(default_factory=list)


class SkillValidationView(ApplicationDTO):
    valid: bool
    skills: list[SkillView] = Field(default_factory=list)
    diagnostics: list[SkillDiagnosticView] = Field(default_factory=list)


class ManagedSkillResultView(ApplicationDTO):
    name: str
    target: str
    source: str
    scope: Literal["user", "workspace"]


class SkillManagementView(ApplicationDTO):
    action: str
    skills: list[ManagedSkillResultView] = Field(default_factory=list)
    diagnostics: list[SkillDiagnosticView] = Field(default_factory=list)
    change: ConfigurationChange


class SkillsPromptView(ApplicationDTO):
    skill_count: int
    prompt: str


class ConfigurationOverview(ApplicationDTO):
    config_path: str
    providers: ProviderCatalogView
    prompt: SystemPromptConfigView
    permissions: PermissionConfigView
    tool_execution: ToolExecutionConfigView
    queued_inputs: QueuedInputConfigView
    run_budget: RunBudgetConfigView
    agents: AgentRuntimeConfigView
    compaction: CompactionConfigView
    skills: SkillPolicyView
    mcp: MCPConfigCatalogView
