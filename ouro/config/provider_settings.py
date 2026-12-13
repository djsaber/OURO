from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Unpack

from ouro.config import (
    BUILTIN_FAUX_PROVIDER_ID,
    INTEGRATED_PROVIDER_TYPES,
    ProviderConfig,
    ProviderConfigManager,
    ProviderProtocol,
    ProviderTemplateEntry,
    ProviderTemplateStore,
    ProviderType,
)
from ouro.config.endpoints import EndpointChanges, EndpointOptions
from ouro.config.presentation import (
    configuration_change,
    endpoint_catalog_view,
    endpoint_view,
    provider_template_view,
    provider_view,
)
from ouro.config.provider_models import (
    ProviderConnectionOptions,
    ProviderCreationOptions,
    ProviderTemplateOptions,
    ProviderWriteOptions,
)
from ouro.config.views import (
    ConfigurationChange,
    ProviderCatalogView,
    ProviderDefinitionOptions,
    ProviderEditOptions,
    ProviderEndpointCatalogView,
    ProviderEndpointView,
    ProviderTemplateCatalogView,
    ProviderTemplateView,
    ProviderView,
)
from ouro.kernel.errors import ConfigError
from ouro.kernel.request_context import ProviderRetryPolicy


@dataclass(frozen=True)
class ProviderSettings:
    provider_templates: ProviderTemplateStore
    providers: ProviderConfigManager

    def provider_catalog(
        self,
        *,
        change: ConfigurationChange | None = None,
        changed_provider_id: str | None = None,
    ) -> ProviderCatalogView:
        snapshot = self.providers.snapshot(include_builtin=False)
        default_provider_id = (
            None
            if snapshot.default_provider_id == BUILTIN_FAUX_PROVIDER_ID
            else snapshot.default_provider_id
        )
        return ProviderCatalogView(
            config_path=str(snapshot.config_path),
            default_provider_id=default_provider_id,
            changed_provider_id=changed_provider_id,
            providers=[
                provider_view(
                    provider,
                    is_default=provider.provider_id == snapshot.default_provider_id,
                )
                for provider in snapshot.providers
            ],
            change=change,
        )

    def provider(self, provider_id: str | None = None) -> ProviderView:
        snapshot = self.providers.snapshot(include_builtin=False)
        target_id = provider_id or (
            None
            if snapshot.default_provider_id == BUILTIN_FAUX_PROVIDER_ID
            else snapshot.default_provider_id
        )
        if target_id is None:
            raise ConfigError("default provider is not configured")
        provider = snapshot.provider(target_id)
        if provider is None:
            raise ConfigError(f"provider not found: {target_id}")
        return provider_view(
            provider,
            is_default=provider.provider_id == snapshot.default_provider_id,
        )

    def provider_template_catalog(
        self, template_id: str | None = None
    ) -> ProviderTemplateCatalogView:
        snapshot = self.provider_templates.catalog()
        entries = (
            (snapshot.get_entry(template_id),)
            if template_id is not None
            else (entry for entry in snapshot.entries if entry.enabled)
        )
        return ProviderTemplateCatalogView(
            templates=[
                provider_template_view(entry.template, deprecated=entry.deprecated)
                for entry in entries
            ],
            notices=list(snapshot.notices),
        )

    def provider_template(self, template_id: str) -> ProviderTemplateView:
        entry = self.provider_templates.get_entry(template_id)
        return provider_template_view(entry.template, deprecated=entry.deprecated)

    def restore_provider_template(self, template_id: str) -> ProviderTemplateView:
        return provider_template_view(self.provider_templates.restore(template_id))

    def add_provider(self, **options: Unpack[ProviderDefinitionOptions]) -> ProviderCatalogView:
        return self._install_provider(None, **options)

    def replace_provider(
        self, provider_id: str, **options: Unpack[ProviderDefinitionOptions]
    ) -> ProviderCatalogView:
        if provider_id is None:
            raise ConfigError("provider id is required")
        return self._install_provider(provider_id, **options)

    def _install_provider(
        self,
        provider_id: str | None,
        /,
        *,
        display_name: str,
        provider_type: ProviderType,
        protocol: ProviderProtocol | None = None,
        auth_driver: str | None = None,
        model: str | None = None,
        enabled: bool = True,
        make_default: bool = False,
        **options: Unpack[ProviderEditOptions],
    ) -> ProviderCatalogView:
        settings = _provider_write_options(None, **options)
        if provider_type in INTEGRATED_PROVIDER_TYPES:
            entry = self.provider_templates.get_entry(provider_type)
            self._validate_template_protocol(entry, protocol)
            template_options = ProviderTemplateOptions(
                template_origin=entry.origin,
                auth_driver=auth_driver,
                model_id=model,
                enabled=enabled,
                make_default=make_default,
                **settings,
            )
            if provider_id is None:
                saved = self.providers.create_from_template(
                    entry.template, display_name=display_name, **template_options
                )
            else:
                saved = self.providers.replace_from_template(
                    entry.template,
                    provider_id=provider_id,
                    display_name=display_name,
                    **template_options,
                )
        else:
            self._reject_template_options(provider_type, model=model, make_default=make_default)
            creation = ProviderCreationOptions(
                display_name=display_name,
                provider_type=provider_type,
                protocol=protocol,
                auth_driver=auth_driver,
                enabled=enabled,
                **settings,
            )
            if provider_id is None:
                saved = self.providers.create_provider(**creation)
            else:
                saved = self.providers.replace_provider(provider_id, **creation)
        return self.provider_catalog(
            change=configuration_change(
                "providers", "created" if provider_id is None else "replaced", "next_request"
            ),
            changed_provider_id=saved.provider_id,
        )

    def update_provider(
        self,
        provider_id: str,
        *,
        display_name: str | None = None,
        model: str | None = None,
        enabled: bool | None = None,
        make_default: bool = False,
        **options: Unpack[ProviderEditOptions],
    ) -> ProviderCatalogView:
        with self.providers.mutation():
            current = self._require_provider(provider_id)
            settings = _provider_write_options(current.retry_policy, **options)
            if current.provider_type not in INTEGRATED_PROVIDER_TYPES:
                self._reject_template_options(
                    current.provider_type, model=model, make_default=False
                )
            self.providers.update_provider(
                provider_id,
                display_name=display_name,
                model_id=model,
                enabled=enabled,
                make_default=make_default,
                **settings,
            )
        return self.provider_catalog(
            change=configuration_change("providers", "updated", "next_request"),
            changed_provider_id=provider_id,
        )

    def reset_provider(self, provider_id: str) -> ProviderCatalogView:
        self.providers.reset_provider(provider_id)
        return self.provider_catalog(
            change=configuration_change("providers", "reset", "next_request"),
            changed_provider_id=provider_id,
        )

    @staticmethod
    def _validate_template_protocol(
        entry: ProviderTemplateEntry,
        protocol: ProviderProtocol | None,
    ) -> None:
        if protocol is not None and protocol != entry.template.protocol:
            raise ConfigError(
                f"protocol does not match template {entry.template.template_id}: "
                f"{protocol} != {entry.template.protocol}; "
                "use provider type custom with an explicit protocol"
            )

    @staticmethod
    def _reject_template_options(
        provider_type: ProviderType,
        *,
        model: str | None,
        make_default: bool,
    ) -> None:
        if model is not None:
            raise ConfigError(
                "--model requires an integrated provider type; "
                f"{provider_type} uses explicit endpoint commands"
            )
        if make_default:
            raise ConfigError(
                "--default requires a provider with a default endpoint; "
                "add an endpoint and then use provider use"
            )

    def use_provider(self, provider_id: str) -> ProviderCatalogView:
        self._require_provider(provider_id)
        self.providers.set_default_provider(provider_id)
        return self.provider_catalog(
            change=configuration_change("providers", "default_changed", "next_request")
        )

    def remove_provider(self, provider_id: str) -> ProviderCatalogView:
        self.providers.remove_provider(provider_id)
        return self.provider_catalog(
            change=configuration_change("providers", "removed", "next_request")
        )

    def endpoint_catalog(self, provider_id: str) -> ProviderEndpointCatalogView:
        provider = self._require_provider(provider_id)
        return endpoint_catalog_view(provider)

    def endpoint(self, provider_id: str, endpoint_id: str | None = None) -> ProviderEndpointView:
        provider = self._require_provider(provider_id)
        endpoint = provider.endpoint(endpoint_id)
        if endpoint is None:
            target = endpoint_id or provider.default_endpoint or "<default>"
            raise ConfigError(f"endpoint not found: {provider_id}/{target}")
        return endpoint_view(endpoint, default_endpoint=provider.default_endpoint)

    def add_endpoint(
        self,
        provider_id: str,
        *,
        model: str,
        make_default: bool = False,
        **options: Unpack[EndpointOptions],
    ) -> ProviderEndpointCatalogView:
        provider, created = self.providers.create_endpoint_with_provider(
            provider_id, model_id=model, make_default=make_default, **options
        )
        return endpoint_catalog_view(
            provider,
            change=configuration_change("providers", "endpoint_created", "next_request"),
            changed_endpoint_id=created.endpoint_id,
        )

    def create_endpoint(
        self,
        provider_id: str,
        *,
        model: str,
        make_default: bool = False,
        **options: Unpack[EndpointOptions],
    ) -> ProviderEndpointView:
        provider, created = self.providers.create_endpoint_with_provider(
            provider_id, model_id=model, make_default=make_default, **options
        )
        return endpoint_view(created, default_endpoint=provider.default_endpoint)

    def update_endpoint(
        self,
        provider_id: str,
        endpoint_id: str,
        *,
        make_default: bool = False,
        **changes: Unpack[EndpointChanges],
    ) -> ProviderEndpointCatalogView:
        updated = self.providers.update_endpoint(
            provider_id, endpoint_id, make_default=make_default, **changes
        )
        return endpoint_catalog_view(
            self._require_provider(provider_id),
            change=configuration_change("providers", "endpoint_updated", "next_request"),
            changed_endpoint_id=updated.endpoint_id,
        )

    def use_endpoint(self, provider_id: str, endpoint_id: str) -> ProviderEndpointCatalogView:
        self.providers.set_default_route(provider_id, endpoint_id)
        return endpoint_catalog_view(
            self._require_provider(provider_id),
            change=configuration_change("providers", "default_route_changed", "next_request"),
        )

    def remove_endpoint(
        self,
        provider_id: str,
        endpoint_id: str,
    ) -> ProviderEndpointCatalogView:
        self.providers.remove_endpoint(provider_id, endpoint_id)
        return endpoint_catalog_view(
            self._require_provider(provider_id),
            change=configuration_change("providers", "endpoint_removed", "next_request"),
        )

    def _require_provider(self, provider_id: str) -> ProviderConfig:
        provider = self.providers.get_provider(provider_id, include_builtin=False)
        if provider is None:
            raise ConfigError(f"provider not found: {provider_id}")
        return provider


def _provider_write_options(
    current_retry: ProviderRetryPolicy | None,
    /,
    *,
    timeout: float | None = None,
    retry_policy: ProviderRetryPolicy | None = None,
    retry_max_attempts: int | None = None,
    retry_initial_backoff_seconds: float | None = None,
    retry_max_backoff_seconds: float | None = None,
    retry_backoff_multiplier: float | None = None,
    **connection: Unpack[ProviderConnectionOptions],
) -> ProviderWriteOptions:
    overrides = {
        key: value
        for key, value in {
            "max_attempts": retry_max_attempts,
            "initial_backoff_seconds": retry_initial_backoff_seconds,
            "max_backoff_seconds": retry_max_backoff_seconds,
            "backoff_multiplier": retry_backoff_multiplier,
        }.items()
        if value is not None
    }
    if overrides:
        if retry_policy is not None:
            raise ConfigError("retry_policy cannot be combined with individual retry options")
        try:
            base = current_retry or ProviderRetryPolicy()
            retry_policy = ProviderRetryPolicy(**(asdict(base) | overrides))
        except ValueError as exc:
            raise ConfigError(f"invalid provider retry policy: {exc}") from exc
    return ProviderWriteOptions(timeout_seconds=timeout, retry_policy=retry_policy, **connection)
