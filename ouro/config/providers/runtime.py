from __future__ import annotations

from typing import Any

from ouro.config.credentials import CredentialRef
from ouro.config.provider_models import (
    ProviderConfig,
    ProviderRuntimeOptions,
    default_api_path,
    resolve_provider_connection,
    validate_credential_binding,
    validate_endpoint,
    validate_provider_headers,
    validate_provider_protocol,
)
from ouro.config.reasoning import EndpointReasoningConfig
from ouro.kernel.errors import ConfigError
from ouro.kernel.ports.provider import ModelMetadata
from ouro.kernel.reasoning import ReasoningRequest
from ouro.kernel.usage import BillingMode


def runtime_options_from_config(
    provider: ProviderConfig,
    *,
    endpoint_id: str | None,
) -> ProviderRuntimeOptions:
    """Resolve one configured endpoint into provider-construction options."""

    endpoint = provider.endpoint(endpoint_id)
    if endpoint is None:
        target = endpoint_id or provider.default_endpoint or "<default>"
        raise ConfigError(f"endpoint not found: {provider.provider_id}/{target}")
    return ProviderRuntimeOptions(
        protocol=provider.protocol,
        auth_driver=provider.auth_driver,
        service_policy=resolve_provider_connection(
            provider.provider_type, provider.protocol, provider.auth_driver
        ).service_policy,
        provider_id=provider.provider_id,
        endpoint_id=endpoint.endpoint_id,
        model=endpoint.model_id,
        base_url=endpoint.base_url or provider.base_url,
        api_path=endpoint.api_path or provider.api_path or default_api_path(provider.protocol),
        credential_ref=None if provider.protocol == "faux" else provider.credential_ref,
        timeout=provider.timeout_seconds,
        temperature=endpoint.temperature,
        context_window=endpoint.context_window,
        max_output_tokens=endpoint.max_output_tokens,
        supports_tools=endpoint.supports_tools,
        supports_image_input=endpoint.supports_image_input,
        supports_audio_input=endpoint.supports_audio_input,
        supports_video_input=endpoint.supports_video_input,
        supports_inline_system_messages=endpoint.supports_inline_system_messages,
        system_prompt_message_role=endpoint.system_prompt_message_role,
        supports_streaming=endpoint.supports_streaming,
        supports_structured_output=endpoint.supports_structured_output,
        reasoning=endpoint.reasoning,
        reasoning_text_field=endpoint.reasoning_text_field,
        retry_policy=provider.retry_policy,
        headers=dict(provider.headers),
        extra={**provider.extra, **endpoint.request_options},
    )


def merge_runtime_options(
    base: ProviderRuntimeOptions,
    override: ProviderRuntimeOptions,
) -> ProviderRuntimeOptions:
    """Apply explicit runtime options over the selected configured endpoint."""

    if (
        base.auth_driver is not None
        and override.auth_driver is not None
        and override.auth_driver != base.auth_driver
    ):
        raise ConfigError("runtime options cannot change a configured authentication driver")
    if (
        base.auth_driver not in (None, "static")
        and override.credential_ref is not None
        and override.credential_ref != base.credential_ref
    ):
        raise ConfigError("runtime options cannot change a managed credential binding")
    if override.service_policy is not None and override.service_policy != base.service_policy:
        raise ConfigError("runtime options cannot override the product service policy")
    # These endpoint settings can be explicitly cleared. For other options None
    # means the caller has no override, including when it was supplied by a CLI.
    clearable = {"max_output_tokens", "system_prompt_message_role", "reasoning_text_field"}
    values = dict(base)
    for name, value in override:
        supplied = name in override.model_fields_set if name in clearable else value is not None
        if supplied:
            values[name] = value
    values.update(
        auth_driver=override.auth_driver or base.auth_driver or "static",
        service_policy=base.service_policy,
        extra=_merge_extra(base.extra, override.extra),
    )
    if base.auth_driver not in (None, "static") and (
        override.api_key is not None or override.api_key_env is not None
    ):
        raise ConfigError("runtime options cannot override managed authentication")
    return ProviderRuntimeOptions.model_validate(values)


def runtime_credential(options: ProviderRuntimeOptions) -> CredentialRef:
    if options.api_key_env:
        return CredentialRef.parse(f"env:{options.api_key_env}")
    if options.api_key is not None:
        return CredentialRef.parse(options.api_key)
    if options.credential_ref is not None:
        return options.credential_ref
    return CredentialRef()


def validate_runtime_options(options: ProviderRuntimeOptions) -> None:
    """Validate the final wire contract after all configuration and overrides are merged."""
    if options.timeout is not None and not 0 < options.timeout < float("inf"):
        raise ConfigError("timeout must be positive and finite")
    driver = options.auth_driver if options.auth_driver is not None else "static"
    try:
        validate_provider_headers(options.protocol or "faux", options.headers)
        protocol = validate_provider_protocol(options.protocol or "faux")
        validate_endpoint(protocol, options, options.extra or {})
        validate_credential_binding(driver, options.credential_ref or CredentialRef())
    except ValueError as exc:
        raise ConfigError(str(exc)) from None
    if driver != "static":
        if options.api_key is not None or options.api_key_env is not None:
            raise ConfigError("API Key overrides cannot be combined with managed authentication")
        if not options.service_policy:
            raise ConfigError("managed authentication requires a product service policy")


def _merge_extra(
    base: dict[str, Any] | None,
    override: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if base is None and override is None:
        return None
    merged = dict(base or {})
    merged.update(override or {})
    return merged


def model_metadata(
    options: ProviderRuntimeOptions,
    *,
    provider_id: str,
    model_id: str,
    billing_mode: BillingMode,
) -> ModelMetadata:
    context_window = 128_000 if options.context_window is None else options.context_window
    if options.temperature is not None and not 0.0 <= options.temperature <= 2.0:
        raise ConfigError("temperature must be between 0 and 2")

    supports_structured_output = bool(options.supports_structured_output)
    reasoning = options.reasoning or EndpointReasoningConfig()
    try:
        return ModelMetadata(
            model_id=model_id,
            billing_mode=billing_mode,
            provider_id=provider_id,
            endpoint_id=options.endpoint_id,
            display_name=model_id,
            context_window=context_window,
            max_output_tokens=options.max_output_tokens,
            temperature=options.temperature,
            supports_tools=True if options.supports_tools is None else options.supports_tools,
            supports_image_input=bool(options.supports_image_input),
            supports_audio_input=bool(options.supports_audio_input),
            supports_video_input=bool(options.supports_video_input),
            supports_inline_system_messages=bool(options.supports_inline_system_messages),
            supports_streaming=True
            if options.supports_streaming is None
            else options.supports_streaming,
            supports_structured_output=supports_structured_output,
            reasoning=reasoning.capability,
            reasoning_request=options.reasoning_request or ReasoningRequest(),
        )
    except ValueError as exc:
        raise ConfigError(f"invalid model metadata: {exc}") from exc
