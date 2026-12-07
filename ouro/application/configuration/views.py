from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from ouro.application.contracts.configuration import (
    CompactionConfigView,
    CompactionModelConfigView,
    ConfigurationChange,
    ConfigurationEffectiveFrom,
    ConfigurationSection,
    CredentialStatus,
    MCPServerConfigView,
    PermissionConfigView,
    ProviderEndpointCatalogView,
    ProviderEndpointView,
    ProviderTemplateView,
    ProviderView,
    QueuedInputConfigView,
    RunBudgetConfigView,
    SkillCatalogView,
    SkillDiagnosticView,
    SkillLoadingView,
    SkillPolicyView,
    SkillRootView,
    SkillToggleView,
    SkillView,
    ToolExecutionConfigView,
)
from ouro.config import (
    CompactionConfig,
    CredentialResolver,
    PermissionConfigSnapshot,
    ProviderConfig,
    ProviderEndpointConfig,
    ProviderTemplate,
    QueuedInputConfig,
    ToolExecutionConfig,
    endpoint_config_to_public_dict,
    permission_config_to_public_dict,
)
from ouro.config.endpoints import redact_sensitive_mapping
from ouro.config.provider_headers import public_provider_headers
from ouro.config.provider_models import resolve_provider_connection
from ouro.config.skills import SKILL_DOMAINS, SKILL_GRANULARITIES, SkillDiscoveryConfig
from ouro.core.errors import CredentialError
from ouro.core.run_budget import RunBudgetPolicy
from ouro.mcp import MCPServerConfig, mcp_config_to_public_dict
from ouro.skills import SkillCatalog, SkillDiagnostic, SkillMetadata
from ouro.skills.context import SkillRoot


def configuration_change(
    section: ConfigurationSection,
    action: str,
    effective_from: ConfigurationEffectiveFrom,
) -> ConfigurationChange:
    return ConfigurationChange(
        section=section,
        action=action,
        effective_from=effective_from,
    )


def permission_view(
    snapshot: PermissionConfigSnapshot, change: ConfigurationChange | None
) -> PermissionConfigView:
    return PermissionConfigView(**permission_config_to_public_dict(snapshot), change=change)


def tool_execution_view(
    config: ToolExecutionConfig, path: Path, change: ConfigurationChange | None
) -> ToolExecutionConfigView:
    return ToolExecutionConfigView(
        config_path=str(path),
        mode=config.mode,
        max_concurrency=config.max_concurrency,
        max_output_chars=config.max_output_chars,
        change=change,
    )


def queued_input_view(
    config: QueuedInputConfig, path: Path, change: ConfigurationChange | None
) -> QueuedInputConfigView:
    return QueuedInputConfigView(
        config_path=str(path), consumption_mode=config.consumption_mode, change=change
    )


def run_budget_view(
    policy: RunBudgetPolicy, path: Path, change: ConfigurationChange | None
) -> RunBudgetConfigView:
    return RunBudgetConfigView(config_path=str(path), **policy.model_dump(), change=change)


def mcp_server_view(config: MCPServerConfig) -> MCPServerConfigView:
    public = mcp_config_to_public_dict(config)
    public["server_id"] = config.server_id
    public.pop("metadata", None)
    return MCPServerConfigView.model_validate(public)


def provider_view(provider: ProviderConfig, *, is_default: bool) -> ProviderView:
    return ProviderView(
        provider_id=provider.provider_id,
        display_name=provider.display_name,
        provider_type=provider.provider_type,
        protocol=provider.protocol,
        auth_driver=provider.auth_driver,
        notice=resolve_provider_connection(
            provider.provider_type, provider.protocol, provider.auth_driver
        ).notice,
        credential=credential_status(provider),
        enabled=provider.enabled,
        timeout=provider.timeout_seconds,
        retry_policy=provider.retry_policy,
        base_url=provider.base_url,
        api_path=provider.api_path,
        headers=public_provider_headers(provider.headers),
        provider_options=redact_sensitive_mapping(provider.extra),
        default=is_default,
        default_endpoint=provider.default_endpoint,
        endpoints=[
            endpoint_view(endpoint, default_endpoint=provider.default_endpoint)
            for endpoint in provider.endpoints
        ],
        template_id=provider.template.template_id if provider.template is not None else None,
        template_origin=(provider.template.origin if provider.template is not None else None),
        template_revision=(provider.template.revision if provider.template is not None else None),
    )


def endpoint_view(
    endpoint: ProviderEndpointConfig,
    *,
    default_endpoint: str | None,
) -> ProviderEndpointView:
    return ProviderEndpointView.model_validate(
        {
            **endpoint_config_to_public_dict(endpoint),
            "default": endpoint.endpoint_id == default_endpoint,
        }
    )


def endpoint_catalog_view(
    provider: ProviderConfig,
    *,
    change: ConfigurationChange | None = None,
    changed_endpoint_id: str | None = None,
) -> ProviderEndpointCatalogView:
    return ProviderEndpointCatalogView(
        provider_id=provider.provider_id,
        provider_display_name=provider.display_name,
        default_endpoint=provider.default_endpoint,
        changed_endpoint_id=changed_endpoint_id,
        endpoints=[
            endpoint_view(endpoint, default_endpoint=provider.default_endpoint)
            for endpoint in provider.endpoints
        ],
        change=change,
    )


def provider_template_view(
    template: ProviderTemplate,
    *,
    deprecated: bool = False,
) -> ProviderTemplateView:
    return ProviderTemplateView(
        template_id=template.template_id,
        display_name=template.display_name,
        description=template.description,
        provider_type=template.provider_type,
        protocol=template.protocol,
        auth_driver=template.auth_driver,
        notice=resolve_provider_connection(
            template.provider_type, template.protocol, template.auth_driver
        ).notice,
        credential_env=template.credential_env,
        base_url=template.base_url,
        api_path=template.api_path,
        headers=public_provider_headers(template.headers),
        default_endpoint=template.default_endpoint,
        endpoints=[
            endpoint_view(endpoint, default_endpoint=template.default_endpoint)
            for endpoint in template.endpoints
        ],
        documentation_url=template.documentation_url,
        verified_on=template.verified_on,
        deprecated=deprecated,
    )


def credential_status(provider: ProviderConfig) -> CredentialStatus:
    reference = provider.credential_ref.display()
    if provider.credential_ref.type == "managed":
        return CredentialStatus(reference=reference, state="managed", configured=True)
    if provider.protocol == "faux":
        return CredentialStatus(
            reference=reference,
            state="not_required",
            configured=False,
        )
    configured = provider.credential_ref.type != "none"
    available = False
    if configured:
        try:
            available = CredentialResolver().resolve(provider.credential_ref) is not None
        except CredentialError:
            available = False
    return CredentialStatus(
        reference=reference,
        state="configured" if available else "missing",
        configured=configured,
    )


def compaction_view(
    config: CompactionConfig,
    *,
    config_path: Path,
    change: ConfigurationChange | None = None,
) -> CompactionConfigView:
    return CompactionConfigView(
        config_path=str(config_path),
        strategy_id=config.strategy_id,
        fallback_strategy_id=config.fallback_strategy_id,
        policy=config.policy.model_dump(mode="json"),
        model=CompactionModelConfigView.model_validate(config.model.model_dump()),
        change=change,
    )


def skill_loading_view(config: SkillDiscoveryConfig) -> SkillLoadingView:
    return SkillLoadingView(
        domains={key: key not in config.disabled_domains for key in SKILL_DOMAINS},
        granularities={
            key: key not in config.disabled_granularities for key in SKILL_GRANULARITIES
        },
    )


def skill_policy_view(
    config: SkillDiscoveryConfig,
    config_path: Path,
    roots: list[SkillRoot],
    diagnostics: list[SkillDiagnostic],
    *,
    change: ConfigurationChange | None = None,
) -> SkillPolicyView:
    return SkillPolicyView(
        config_path=str(config_path),
        disabled_packages=sorted(
            config.disabled_packages, key=lambda item: (item.scope, item.folder)
        ),
        **skill_loading_view(config).model_dump(),
        sources=skill_root_views(roots),
        diagnostics=[skill_diagnostic_view(issue) for issue in diagnostics],
        paths=[item.model_dump(mode="json") for item in config.paths],
        change=change,
    )


def skill_root_views(roots: Iterable[SkillRoot]) -> list[SkillRootView]:
    locations = {(root.scope, root.path): root for root in roots}
    return [
        SkillRootView(
            path=str(root.path),
            source=root.source,
            source_id=root.source_id,
            scope=root.scope,
            origin=root.origin,
            enabled=root.enabled,
            exists=root.path.exists(),
        )
        for root in locations.values()
    ]


def skill_catalog_view(
    roots: list[SkillRoot],
    catalog: SkillCatalog,
) -> SkillCatalogView:
    return SkillCatalogView(
        roots=skill_root_views(roots),
        skills=[skill_view(skill) for skill in catalog.skills],
        diagnostics=[skill_diagnostic_view(item) for item in catalog.diagnostics],
    )


def skill_view(skill: SkillMetadata) -> SkillView:
    return SkillView(
        **skill.model_dump(exclude={"plugin"}),
        plugin_id=skill.plugin.plugin_id if skill.plugin else None,
        plugin_name=skill.plugin.plugin_name if skill.plugin else None,
    )


def skill_diagnostic_view(item: SkillDiagnostic) -> SkillDiagnosticView:
    return SkillDiagnosticView.model_validate(item.model_dump())


def skill_toggle_view(skill: SkillMetadata) -> SkillToggleView:
    return SkillToggleView(
        skill=skill_view(skill),
        change=configuration_change(
            "skills", "enabled" if skill.enabled else "disabled", "next_request"
        ),
    )
