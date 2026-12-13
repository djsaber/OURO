from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractContextManager
from copy import deepcopy
from pathlib import Path
from threading import Event
from typing import Any, Unpack

from pydantic import ValidationError

from ouro.config.credentials import CredentialRef
from ouro.config.endpoints import EndpointChanges, EndpointOptions, ProviderEndpointConfig
from ouro.config.file import JsonConfigFile, atomic_config_update
from ouro.config.provider_headers import configured_provider_headers
from ouro.config.provider_models import (
    BUILTIN_FAUX_PROVIDER_ID,
    ProviderConfig,
    ProviderConfigSnapshot,
    ProviderCreationOptions,
    ProviderProtocol,
    ProviderRuntimeOptions,
    ProviderTemplateOptions,
    ProviderTemplateOrigin,
    ProviderType,
    builtin_faux_provider,
    resolve_provider_connection,
)
from ouro.config.provider_templates import ProviderTemplate, get_provider_template
from ouro.config.providers.codec import provider_config_from_mapping, provider_config_to_raw
from ouro.config.providers.runtime import merge_runtime_options, runtime_options_from_config
from ouro.kernel.errors import ConfigError, InvalidConfigDataError
from ouro.kernel.request_context import ProviderRetryPolicy
from ouro.kernel.values import new_id


class ProviderConfigManager:
    def __init__(self, root: str | Path | None = None) -> None:
        self._file = JsonConfigFile(root, name="providers.json")
        self.root = self._file.root
        self.config_path = self._file.path

    def mutation(
        self, *, timeout: float = 10.0, cancel_event: Event | None = None
    ) -> AbstractContextManager[None]:
        """Hold a short synchronous transaction over Provider configuration.

        Enter, read/check, and exit in the same thread; never hold across await.
        """
        return self._file.mutation(timeout=timeout, cancel_event=cancel_event)

    def snapshot(self, *, include_builtin: bool = True) -> ProviderConfigSnapshot:
        raw = self.load_raw()
        try:
            configured = self._configured_providers(raw)
            default_provider_id = self._default_provider_id(raw, configured)
            if (
                default_provider_id != BUILTIN_FAUX_PROVIDER_ID
                and default_provider_id not in configured
            ):
                raise ConfigError(f"default provider not found: {default_provider_id}")
        except ConfigError as exc:
            raise InvalidConfigDataError(str(exc)) from exc
        providers = dict(configured)
        if include_builtin:
            providers.setdefault(BUILTIN_FAUX_PROVIDER_ID, builtin_faux_provider())
            if default_provider_id not in providers:
                default_provider_id = BUILTIN_FAUX_PROVIDER_ID
        return ProviderConfigSnapshot(
            default_provider_id=default_provider_id,
            providers=tuple(providers[key] for key in sorted(providers)),
            config_path=self.config_path,
        )

    def get_provider(
        self,
        provider_id: str,
        *,
        include_builtin: bool = True,
    ) -> ProviderConfig | None:
        return self.snapshot(include_builtin=include_builtin).provider(provider_id)

    def get_endpoint(
        self,
        provider_id: str,
        endpoint_id: str | None = None,
    ) -> ProviderEndpointConfig | None:
        provider = self.get_provider(provider_id)
        return provider.endpoint(endpoint_id) if provider is not None else None

    def default_provider(self) -> ProviderConfig:
        snapshot = self.snapshot()
        providers = {provider.provider_id: provider for provider in snapshot.providers}
        return providers.get(snapshot.default_provider_id) or builtin_faux_provider()

    def require_default_route(self) -> str:
        """Return the explicitly selected user route, excluding the Faux fallback."""

        provider = self.default_provider()
        if provider.provider_id == BUILTIN_FAUX_PROVIDER_ID or not provider.enabled:
            raise ConfigError("system default endpoint is not configured")
        endpoint = provider.endpoint()
        if endpoint is None:
            raise ConfigError("system default endpoint is not configured")
        return f"{provider.provider_id}/{endpoint.endpoint_id}"

    def resolve_runtime_options(
        self,
        runtime_options: ProviderRuntimeOptions,
        *,
        snapshot: ProviderConfigSnapshot | None = None,
    ) -> ProviderRuntimeOptions:
        snapshot = snapshot or self.snapshot()
        providers = {provider.provider_id: provider for provider in snapshot.providers}

        requested_id = runtime_options.provider_id
        requested_is_configured = requested_id is not None and requested_id in providers
        if (
            requested_id is not None
            and not requested_is_configured
            and runtime_options.protocol is None
        ):
            raise ConfigError(f"provider not found: {requested_id}")

        selected_id = (
            requested_id
            if requested_is_configured and requested_id is not None
            else snapshot.default_provider_id
        )
        selected = providers.get(selected_id) or builtin_faux_provider()
        if (
            requested_is_configured
            and runtime_options.protocol is not None
            and runtime_options.protocol != selected.protocol
        ):
            raise ConfigError(
                f"protocol does not match configured provider {selected.provider_id}: "
                f"{runtime_options.protocol} != {selected.protocol}"
            )

        ad_hoc_provider = (requested_id is not None and not requested_is_configured) or (
            requested_id is None
            and runtime_options.protocol is not None
            and runtime_options.protocol != selected.protocol
        )
        if ad_hoc_provider:
            if runtime_options.auth_driver not in (None, "static"):
                raise ConfigError("managed authentication requires a configured provider")
            if runtime_options.endpoint_id is not None:
                raise ConfigError("--endpoint requires a configured provider")
            base_options = ProviderRuntimeOptions(protocol=runtime_options.protocol)
        else:
            if not selected.enabled:
                raise ConfigError(f"provider is disabled: {selected.provider_id}")
            base_options = runtime_options_from_config(
                selected,
                endpoint_id=runtime_options.endpoint_id,
            )
        return merge_runtime_options(base_options, runtime_options)

    @atomic_config_update
    def create_provider(self, **options: Unpack[ProviderCreationOptions]) -> ProviderConfig:
        """Create a provider with an identity owned by OURO."""
        return self._write_new_provider(None, **options)

    @atomic_config_update
    def replace_provider(
        self, provider_id: str, **options: Unpack[ProviderCreationOptions]
    ) -> ProviderConfig:
        """Replace an existing provider and discard its endpoint registry."""
        return self._write_new_provider(self._validate_mutable_provider_id(provider_id), **options)

    def _write_new_provider(
        self,
        provider_id: str | None,
        /,
        *,
        display_name: str,
        provider_type: ProviderType,
        protocol: ProviderProtocol | None = None,
        auth_driver: str | None = None,
        base_url: str | None = None,
        api_path: str | None = None,
        api_key: str | None = None,
        api_key_env: str | None = None,
        timeout_seconds: float | None = None,
        retry_policy: ProviderRetryPolicy | None = None,
        headers: Mapping[str, Any] | None = None,
        provider_options: Mapping[str, Any] | None = None,
        enabled: bool = True,
    ) -> ProviderConfig:
        self._reject_faux_type(provider_type)
        raw = self.load_raw()
        configured = self._configured_providers(raw)
        if provider_id is not None and provider_id not in configured:
            raise ConfigError(f"provider not found: {provider_id}")
        try:
            connection = resolve_provider_connection(provider_type, protocol, auth_driver)
            provider = ProviderConfig(
                provider_id=provider_id if provider_id is not None else new_id("provider"),
                display_name=display_name,
                provider_type=provider_type,
                protocol=connection.protocol,
                auth_driver=connection.auth_driver,
                credential_ref=self._updated_credential(
                    self._initial_credential(connection.auth_driver),
                    api_key=api_key,
                    api_key_env=api_key_env,
                ),
                base_url=base_url,
                api_path=api_path,
                timeout_seconds=timeout_seconds if timeout_seconds is not None else 60.0,
                retry_policy=retry_policy or ProviderRetryPolicy(),
                headers=dict(headers or {}),
                extra=dict(provider_options or {}),
                enabled=enabled,
            )
        except (ValueError, ValidationError) as exc:
            raise ConfigError(f"invalid provider config: {exc}") from exc
        self._store_provider(raw, configured=configured, provider=provider, make_default=False)
        return provider

    @atomic_config_update
    def update_provider(
        self,
        provider_id: str,
        *,
        display_name: str | None = None,
        model_id: str | None = None,
        base_url: str | None = None,
        api_path: str | None = None,
        api_key: str | None = None,
        api_key_env: str | None = None,
        timeout_seconds: float | None = None,
        retry_policy: ProviderRetryPolicy | None = None,
        headers: Mapping[str, Any] | None = None,
        provider_options: Mapping[str, Any] | None = None,
        enabled: bool | None = None,
        make_default: bool = False,
    ) -> ProviderConfig:
        """Update mutable settings without changing provider type or protocol."""

        provider_id = self._validate_mutable_provider_id(provider_id)
        raw = self.load_raw()
        configured = self._configured_providers(raw)
        current = configured.get(provider_id)
        if current is None:
            raise ConfigError(f"provider not found: {provider_id}")
        endpoints = current.endpoints
        if model_id is not None:
            if current.default_endpoint is None:
                raise ConfigError("provider has no default endpoint")
            endpoints = tuple(
                item.model_copy(update={"model_id": model_id})
                if item.endpoint_id == current.default_endpoint
                else item
                for item in endpoints
            )
        try:
            provider = ProviderConfig.model_validate(
                current.model_copy(
                    update={
                        "endpoints": endpoints,
                        "display_name": (
                            display_name if display_name is not None else current.display_name
                        ),
                        "credential_ref": self._updated_credential(
                            current.credential_ref,
                            api_key=api_key,
                            api_key_env=api_key_env,
                        ),
                        "base_url": base_url if base_url is not None else current.base_url,
                        "api_path": api_path if api_path is not None else current.api_path,
                        "timeout_seconds": (
                            timeout_seconds
                            if timeout_seconds is not None
                            else current.timeout_seconds
                        ),
                        "retry_policy": retry_policy or current.retry_policy,
                        "headers": (
                            configured_provider_headers(headers)
                            if headers is not None
                            else current.headers
                        ),
                        "extra": (
                            dict(provider_options)
                            if provider_options is not None
                            else current.extra
                        ),
                        "enabled": enabled if enabled is not None else current.enabled,
                    }
                ).model_dump()
            )
        except ValidationError as exc:
            raise ConfigError(f"invalid provider config: {exc}") from exc
        self._store_provider(
            raw, configured=configured, provider=provider, make_default=make_default
        )
        return provider

    @atomic_config_update
    def create_from_template(
        self,
        template: ProviderTemplate,
        *,
        display_name: str | None = None,
        **options: Unpack[ProviderTemplateOptions],
    ) -> ProviderConfig:
        return self._configure_template(template, None, display_name=display_name, **options)

    @atomic_config_update
    def replace_from_template(
        self,
        template: ProviderTemplate,
        *,
        provider_id: str,
        display_name: str,
        **options: Unpack[ProviderTemplateOptions],
    ) -> ProviderConfig:
        target = self._validate_mutable_provider_id(provider_id or "")
        return self._configure_template(template, target, display_name=display_name, **options)

    @atomic_config_update
    def reset_provider(self, provider_id: str) -> ProviderConfig:
        """Restore a bound provider and its endpoint registry in one transaction."""
        raw = self.load_raw()
        configured = self._configured_providers(raw)
        current = configured.get(provider_id)
        if current is None:
            raise ConfigError(f"provider not found: {provider_id}")
        binding = current.template
        if binding is None or binding.origin != "inline":
            raise ConfigError("provider is not bound to a built-in template")
        template = get_provider_template(binding.template_id)
        if current.auth_driver != template.auth_driver:
            raise ConfigError("the built-in template requires a different authentication driver")
        provider = template.instantiate(
            provider_id,
            credential_ref=current.credential_ref,
            endpoint_ids={
                item.template_endpoint_id: item.configured_endpoint_id for item in binding.endpoints
            },
        )
        configured[provider_id] = provider
        self._save_configured_providers(
            raw,
            configured=configured,
            default_provider_id=self._default_provider_id(raw, configured),
        )
        return provider

    def _configure_template(
        self,
        template: ProviderTemplate,
        provider_id: str | None,
        /,
        *,
        template_origin: ProviderTemplateOrigin = "inline",
        auth_driver: str | None = None,
        display_name: str | None = None,
        model_id: str | None = None,
        base_url: str | None = None,
        api_path: str | None = None,
        api_key: str | None = None,
        api_key_env: str | None = None,
        timeout_seconds: float | None = None,
        retry_policy: ProviderRetryPolicy | None = None,
        headers: Mapping[str, Any] | None = None,
        provider_options: Mapping[str, Any] | None = None,
        enabled: bool | None = None,
        make_default: bool = False,
    ) -> ProviderConfig:
        """Apply all template endpoints in one validated config transaction."""

        target_provider_id = new_id("provider") if provider_id is None else provider_id

        raw = self.load_raw()
        configured = self._configured_providers(raw)
        current = configured.get(target_provider_id)
        if provider_id is None and current is not None:
            raise ConfigError(
                f"provider already exists: {target_provider_id}; "
                "use provider update or provider replace"
            )
        if provider_id is not None and current is None:
            raise ConfigError(f"provider not found: {target_provider_id}")

        selected_driver = auth_driver if auth_driver is not None else template.auth_driver
        credential_ref = self._initial_credential(selected_driver)
        credential_ref = self._updated_credential(
            credential_ref, api_key=api_key, api_key_env=api_key_env
        )

        provider = template.instantiate(
            target_provider_id,
            credential_ref=credential_ref,
            origin=template_origin,
            auth_driver=selected_driver,
            display_name=display_name,
            model_id=model_id,
            base_url=base_url,
            api_path=api_path,
            enabled=enabled,
            timeout_seconds=timeout_seconds,
            retry_policy=retry_policy,
            headers=headers,
            provider_options=provider_options,
        )
        self._store_provider(
            raw, configured=configured, provider=provider, make_default=make_default
        )
        return provider

    def create_endpoint(
        self,
        provider_id: str,
        *,
        model_id: str,
        make_default: bool = False,
        **options: Unpack[EndpointOptions],
    ) -> ProviderEndpointConfig:
        _, endpoint = self.create_endpoint_with_provider(
            provider_id, model_id=model_id, make_default=make_default, **options
        )
        return endpoint

    def create_endpoint_with_provider(
        self,
        provider_id: str,
        *,
        model_id: str,
        make_default: bool = False,
        **options: Unpack[EndpointOptions],
    ) -> tuple[ProviderConfig, ProviderEndpointConfig]:
        unknown = options.keys() - EndpointOptions.__optional_keys__
        if unknown:
            raise TypeError(f"unexpected endpoint option: {min(unknown)}")
        fields = {key: value for key, value in options.items() if value is not None}
        return self._save_endpoint(
            provider_id, None, changes={"model_id": model_id, **fields}, make_default=make_default
        )

    def update_endpoint(
        self,
        provider_id: str,
        endpoint_id: str,
        *,
        make_default: bool = False,
        **changes: Unpack[EndpointChanges],
    ) -> ProviderEndpointConfig:
        _, endpoint = self._save_endpoint(
            provider_id, endpoint_id, changes=changes, make_default=make_default
        )
        return endpoint

    @atomic_config_update
    def _save_endpoint(
        self,
        provider_id: str,
        endpoint_id: str | None,
        *,
        changes: Mapping[str, object],
        make_default: bool,
    ) -> tuple[ProviderConfig, ProviderEndpointConfig]:
        provider_id = provider_id.strip()
        raw = self.load_raw()
        configured = self._configured_providers(raw)
        provider = configured.get(provider_id)
        if provider is None:
            raise ConfigError(f"provider not found: {provider_id}")
        if endpoint_id is None:
            endpoint_id = new_id("endpoint")
            values: dict[str, Any] = {"endpoint_id": endpoint_id}
        else:
            existing = provider.endpoint(endpoint_id)
            if existing is None:
                raise ConfigError(f"endpoint not found: {provider_id}/{endpoint_id}")
            values = existing.model_dump()
        try:
            updated = ProviderEndpointConfig.model_validate({**values, **changes})
        except ValidationError as exc:
            raise ConfigError(f"invalid endpoint config: {exc}") from exc

        endpoints = {endpoint.endpoint_id: endpoint for endpoint in provider.endpoints}
        endpoints[endpoint_id] = updated
        default_endpoint = (
            endpoint_id
            if make_default or provider.default_endpoint is None
            else provider.default_endpoint
        )
        provider = provider.model_copy(
            update={
                "endpoints": tuple(endpoints[key] for key in sorted(endpoints)),
                "default_endpoint": default_endpoint,
            }
        )
        try:
            provider = ProviderConfig.model_validate(provider.model_dump())
        except ValidationError as exc:
            raise ConfigError(f"invalid provider config: {exc}") from exc
        configured[provider_id] = provider
        self._save_configured_providers(
            raw,
            configured=configured,
            default_provider_id=self._default_provider_id(raw, configured),
        )
        return provider, updated

    @atomic_config_update
    def set_default_provider(self, provider_id: str) -> ProviderConfig:
        provider = self.get_provider(provider_id)
        if provider is None:
            raise ConfigError(f"provider not found: {provider_id}")
        if not provider.enabled:
            raise ConfigError(f"provider is disabled: {provider_id}")
        if provider.endpoint() is None:
            raise ConfigError(f"provider has no default endpoint: {provider_id}")

        raw = self.load_raw()
        configured = self._configured_providers(raw)
        self._save_configured_providers(
            raw,
            configured=configured,
            default_provider_id=provider_id,
        )
        return provider

    @atomic_config_update
    def set_default_route(
        self,
        provider_id: str,
        endpoint_id: str,
    ) -> ProviderEndpointConfig:
        """Atomically select the global provider/endpoint route."""

        raw = self.load_raw()
        configured = self._configured_providers(raw)
        provider = configured.get(provider_id)
        if provider is None:
            raise ConfigError(f"provider not found: {provider_id}")
        if not provider.enabled:
            raise ConfigError(f"provider is disabled: {provider_id}")
        endpoint = provider.endpoint(endpoint_id)
        if endpoint is None:
            raise ConfigError(f"endpoint not found: {provider_id}/{endpoint_id}")
        configured[provider_id] = provider.model_copy(update={"default_endpoint": endpoint_id})
        self._save_configured_providers(
            raw,
            configured=configured,
            default_provider_id=provider_id,
        )
        return endpoint

    @atomic_config_update
    def remove_provider(self, provider_id: str) -> None:
        raw = self.load_raw()
        configured = self._configured_providers(raw)
        if provider_id not in configured:
            if provider_id == BUILTIN_FAUX_PROVIDER_ID:
                raise ConfigError("built-in provider cannot be removed: faux")
            raise ConfigError(f"provider not found: {provider_id}")

        if self._default_provider_id(raw, configured) == provider_id:
            raise ConfigError(
                f"cannot remove the default provider: {provider_id}; "
                "select another default provider first"
            )

        del configured[provider_id]
        default_provider_id = self._default_provider_id(raw, configured)
        self._save_configured_providers(
            raw,
            configured=configured,
            default_provider_id=default_provider_id,
        )

    @atomic_config_update
    def remove_endpoint(self, provider_id: str, endpoint_id: str) -> None:
        raw = self.load_raw()
        configured = self._configured_providers(raw)
        provider = configured.get(provider_id)
        if provider is None:
            raise ConfigError(f"provider not found: {provider_id}")
        endpoints = {endpoint.endpoint_id: endpoint for endpoint in provider.endpoints}
        if endpoint_id not in endpoints:
            raise ConfigError(f"endpoint not found: {provider_id}/{endpoint_id}")
        if (
            self._default_provider_id(raw, configured) == provider_id
            and provider.default_endpoint == endpoint_id
        ):
            raise ConfigError(
                f"cannot remove the default endpoint: {provider_id}/{endpoint_id}; "
                "select another default endpoint first"
            )
        del endpoints[endpoint_id]
        default_endpoint = provider.default_endpoint
        if default_endpoint == endpoint_id:
            default_endpoint = None
        updated_provider = provider.model_copy(
            update={
                "endpoints": tuple(endpoints[key] for key in sorted(endpoints)),
                "default_endpoint": default_endpoint,
            }
        )
        configured[provider_id] = updated_provider
        default_provider_id = self._default_provider_id(raw, configured)
        self._save_configured_providers(
            raw,
            configured=configured,
            default_provider_id=default_provider_id,
        )

    @staticmethod
    def _validate_mutable_provider_id(provider_id: str) -> str:
        normalized = provider_id.strip()
        if not normalized:
            raise ConfigError("provider id is required")
        if normalized == BUILTIN_FAUX_PROVIDER_ID:
            raise ConfigError("built-in provider cannot be modified: faux")
        return normalized

    @staticmethod
    def _reject_faux_type(provider_type: ProviderType) -> None:
        if provider_type == "faux":
            raise ConfigError("provider type is reserved for the built-in Faux provider: faux")

    @staticmethod
    def _initial_credential(auth_driver: str) -> CredentialRef:
        if auth_driver == "static":
            return CredentialRef()
        return CredentialRef(type="managed", name=new_id("cred"))

    @staticmethod
    def _updated_credential(
        current: CredentialRef,
        *,
        api_key: str | None,
        api_key_env: str | None,
    ) -> CredentialRef:
        if current.type == "managed" and (api_key is not None or api_key_env is not None):
            raise ConfigError("API Key overrides cannot be combined with managed authentication")
        if api_key is not None and api_key_env is not None:
            raise ConfigError("api_key and api_key_env cannot be combined")
        if api_key_env is not None:
            normalized = api_key_env.strip()
            if not normalized:
                raise ConfigError("api key environment variable is required")
            return CredentialRef.parse(f"env:{normalized}")
        if api_key is not None:
            if not api_key:
                raise ConfigError("api key is required")
            return CredentialRef(type="inline", value=api_key)
        return current

    def _store_provider(
        self,
        raw: Mapping[str, Any],
        *,
        configured: dict[str, ProviderConfig],
        provider: ProviderConfig,
        make_default: bool,
    ) -> None:
        previous_default_provider_id = self._default_provider_id(raw, configured)
        if make_default and (not provider.enabled or provider.endpoint() is None):
            raise ConfigError("a default provider must be enabled and have a default endpoint")
        previous = configured.get(provider.provider_id)
        if previous_default_provider_id == provider.provider_id and previous is not None:
            if not provider.enabled:
                raise ConfigError(
                    f"cannot disable the default provider: {provider.provider_id}; "
                    "select another default provider first"
                )
            if not make_default and provider.default_endpoint != previous.default_endpoint:
                raise ConfigError(
                    f"cannot change the default endpoint for {provider.provider_id}; "
                    "select another default endpoint explicitly"
                )
            if (
                previous.default_endpoint is not None
                and provider.endpoint(previous.default_endpoint) is None
            ):
                raise ConfigError(
                    f"cannot remove the default endpoint: "
                    f"{provider.provider_id}/{previous.default_endpoint}; "
                    "select another default endpoint first"
                )
        configured[provider.provider_id] = provider
        if make_default:
            default_provider_id = provider.provider_id
        else:
            default_provider_id = previous_default_provider_id
        self._save_configured_providers(
            raw,
            configured=configured,
            default_provider_id=default_provider_id,
        )

    def load_raw(self) -> dict[str, Any]:
        return self._file.read()

    def _configured_providers(self, raw: Mapping[str, Any]) -> dict[str, ProviderConfig]:
        providers: dict[str, ProviderConfig] = {}
        unsupported = sorted(set(raw) - {"providers"})
        if unsupported:
            raise ConfigError(f"unsupported provider root config fields: {', '.join(unsupported)}")
        providers_section = raw.get("providers")
        if providers_section is not None and not isinstance(providers_section, Mapping):
            raise ConfigError("providers config must be an object")
        if isinstance(providers_section, Mapping):
            unsupported = sorted(set(providers_section) - {"default", "items"})
            if unsupported:
                raise ConfigError(f"unsupported providers config fields: {', '.join(unsupported)}")
            items = providers_section.get("items", {})
            if isinstance(items, Mapping):
                for provider_id, item in items.items():
                    if not isinstance(provider_id, str):
                        raise ConfigError("provider ids must be strings")
                    if not isinstance(item, Mapping):
                        raise ConfigError(f"provider config must be an object: {provider_id}")
                    provider = provider_config_from_mapping(provider_id, item)
                    self._reject_reserved_provider(provider)
                    providers[provider.provider_id] = provider
            else:
                raise ConfigError("providers.items must be an object")

        return providers

    @staticmethod
    def _reject_reserved_provider(provider: ProviderConfig) -> None:
        if provider.provider_id == BUILTIN_FAUX_PROVIDER_ID:
            raise ConfigError("provider id is reserved for the built-in Faux provider: faux")
        if provider.provider_type == "faux" or provider.protocol == "faux":
            raise ConfigError("provider type is reserved for the built-in Faux provider: faux")

    def _default_provider_id(
        self,
        raw: Mapping[str, Any],
        configured: Mapping[str, ProviderConfig],
    ) -> str:
        providers_section = raw.get("providers")
        if isinstance(providers_section, Mapping):
            if "default" in providers_section:
                default_id = providers_section.get("default")
                if not isinstance(default_id, str) or not default_id.strip():
                    raise ConfigError("providers.default must be a non-empty string")
                return default_id.strip()

        return BUILTIN_FAUX_PROVIDER_ID

    def _save_configured_providers(
        self,
        raw: Mapping[str, Any],
        *,
        configured: Mapping[str, ProviderConfig],
        default_provider_id: str,
    ) -> None:
        next_raw = deepcopy(dict(raw))
        next_raw["providers"] = {
            "default": default_provider_id,
            "items": {
                provider_id: provider_config_to_raw(config)
                for provider_id, config in sorted(configured.items())
            },
        }
        self._file.write(next_raw)
