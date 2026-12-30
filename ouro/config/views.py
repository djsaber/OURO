from __future__ import annotations

from typing import Any, Literal, Required

from pydantic import Field, computed_field

from ouro.config.endpoints import ProviderEndpointConfig
from ouro.config.provider_models import (
    ProviderConnectionOptions,
    ProviderProtocol,
    ProviderTemplateOrigin,
    ProviderType,
)
from ouro.kernel.permissions import ToolPolicyOverride
from ouro.kernel.request_context import ProviderRetryPolicy
from ouro.kernel.skill import SkillPackageId
from ouro.kernel.tool import ExternalToolEffect
from ouro.serialization import ApplicationDTO, Diagnostic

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


class ProviderEndpointView(ProviderEndpointConfig):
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

    @property
    def endpoint_count(self) -> int:
        return len(self.endpoints)


class ProviderCatalogView(ApplicationDTO):
    config_path: str
    default_provider_id: str | None = None
    changed_provider_id: str | None = None
    providers: list[ProviderView] = Field(default_factory=list)
    change: ConfigurationChange | None = None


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

    @property
    def endpoint_count(self) -> int:
        return len(self.endpoints)


class ProviderTemplateCatalogView(ApplicationDTO):
    templates: list[ProviderTemplateView] = Field(default_factory=list)
    notices: list[str] = Field(default_factory=list)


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
    policy: ToolPolicyOverride | None = None
    tool_policy_overrides: dict[str, ToolPolicyOverride] = Field(default_factory=dict)
    trust_annotations: bool = False
    tool_effect_overrides: dict[str, ExternalToolEffect] = Field(default_factory=dict)


class SkillRootView(ApplicationDTO):
    scope: str
    path: str
    source: Literal["user", "workspace", "plugin"]
    source_id: str
    origin: str
    enabled: bool
    exists: bool


class SkillDiagnosticView(ApplicationDTO):
    scope: str
    level: Literal["warning", "error"]
    code: str
    message: str
    path: str


class SkillLoadingView(ApplicationDTO):
    domains: dict[str, bool]
    granularities: dict[str, bool]


class SkillPolicyView(SkillLoadingView):
    config_path: str
    disabled_packages: list[SkillPackageId] = Field(default_factory=list)
    sources: list[SkillRootView] = Field(default_factory=list)
    diagnostics: list[SkillDiagnosticView] = Field(default_factory=list)
    paths: list[dict[str, str | bool]] = Field(default_factory=list)
    change: ConfigurationChange | None = None


class SkillView(ApplicationDTO):
    name: str
    description: str
    location: str
    source: Literal["user", "workspace", "plugin"]
    origin: str
    enabled: bool
    plugin_id: str | None = None
    plugin_name: str | None = None
    identity: SkillPackageId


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


class SkillToggleView(ApplicationDTO):
    skill: SkillView
    change: ConfigurationChange


class SkillsPromptView(ApplicationDTO):
    skill_count: int
    prompt: str
