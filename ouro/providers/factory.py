from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypedDict

from ouro.auth.request_auth import RequestAuthenticator
from ouro.config.credentials import CredentialRef, CredentialResolver
from ouro.config.provider_models import (
    ProviderProtocol,
    ProviderRuntimeOptions,
    is_plugin_protocol,
    provider_protocol_spec,
)
from ouro.config.providers.runtime import model_metadata, validate_runtime_options
from ouro.kernel.errors import ConfigError
from ouro.kernel.ports.provider import ModelEndpoint, ModelMetadata
from ouro.kernel.request_context import ProviderRequestPolicy
from ouro.providers.faux import FauxProvider
from ouro.providers.reasoning import ReasoningPayloadEncoder

if TYPE_CHECKING:
    from ouro.providers.http_provider import HTTPConnection


@dataclass(frozen=True)
class ProviderBuildContext:
    options: ProviderRuntimeOptions = field(repr=False)
    model: ModelMetadata
    provider_id: str
    base_url: str | None
    api_key: str | None = field(repr=False)
    timeout: float
    authenticator: RequestAuthenticator | None
    request_policy: ProviderRequestPolicy | None


EndpointBuilder = Callable[[ProviderBuildContext], ModelEndpoint]


def build_model_endpoint(
    options: ProviderRuntimeOptions,
    *,
    credentials: CredentialResolver | None = None,
    authenticator: RequestAuthenticator | None = None,
    request_policy: ProviderRequestPolicy | None = None,
) -> ModelEndpoint:
    validate_runtime_options(options)
    protocol = options.protocol or "faux"
    if is_plugin_protocol(protocol):
        raise ConfigError(f"plugin provider runtime is unavailable: {protocol}")
    if options.auth_driver not in (None, "static") and authenticator is None:
        raise ConfigError("managed request authenticator must be supplied by composition")
    provider_id = _normalized_identifier(
        options.provider_id,
        default=protocol,
        option="--provider",
    )
    assert provider_id is not None
    base_url = options.base_url.strip().rstrip("/") if options.base_url is not None else None
    if provider_protocol_spec(protocol).requires_base_url and not base_url:
        raise ConfigError(f"--base-url is required for {protocol} protocol")
    model_id = _normalized_identifier(
        options.model,
        default="faux" if protocol == "faux" else None,
        option="--endpoint model",
    )
    if model_id is None:
        raise ConfigError(f"--model is required for {protocol} protocol")

    timeout = 60.0 if options.timeout is None else options.timeout
    if not math.isfinite(timeout) or timeout <= 0:
        raise ConfigError("timeout must be positive and finite")

    api_key = None
    if protocol != "faux" and authenticator is None:
        resolver = credentials or CredentialResolver()
        api_key = resolver.resolve(_credential_ref(options))
    context = ProviderBuildContext(
        options=options,
        model=model_metadata(
            options,
            provider_id=provider_id,
            model_id=model_id,
            billing_mode=request_policy.billing_mode if request_policy is not None else "unknown",
        ),
        provider_id=provider_id,
        base_url=base_url,
        api_key=api_key,
        timeout=timeout,
        authenticator=authenticator,
        request_policy=request_policy,
    )
    builder = _ADAPTER_BUILDERS.get(protocol)
    if builder is None:
        raise ConfigError(f"provider protocol adapter is not registered: {protocol}")
    return builder(context)


def _build_faux(context: ProviderBuildContext) -> ModelEndpoint:
    return ModelEndpoint(FauxProvider(), context.model)


class _HTTPOptions(TypedDict):
    connection: HTTPConnection
    api_key: str | None
    authenticator: RequestAuthenticator | None
    request_policy: ProviderRequestPolicy | None
    request_options: Mapping[str, Any] | None
    reasoning_encoder: ReasoningPayloadEncoder


def _http_options(context: ProviderBuildContext) -> _HTTPOptions:
    from ouro.providers.http_provider import HTTPConnection

    options = context.options
    assert context.base_url is not None
    return _HTTPOptions(
        connection=HTTPConnection(
            context.base_url,
            api_path=options.api_path or None,
            provider_id=context.provider_id,
            timeout=context.timeout,
            headers=options.headers,
            retry_policy=options.retry_policy,
        ),
        api_key=context.api_key,
        authenticator=context.authenticator,
        request_policy=context.request_policy,
        request_options=options.extra,
        reasoning_encoder=ReasoningPayloadEncoder(
            options.reasoning.profile if options.reasoning else None
        ),
    )


def _build_openai_chat_completions(context: ProviderBuildContext) -> ModelEndpoint:
    from ouro.providers.openai_chat_completions.adapter import OpenAIChatCompletionsProvider

    provider = OpenAIChatCompletionsProvider(
        reasoning_text_field=context.options.reasoning_text_field,
        **_http_options(context),
    )
    return ModelEndpoint(provider, context.model)


def _build_anthropic_messages(context: ProviderBuildContext) -> ModelEndpoint:
    from ouro.providers.anthropic_messages.adapter import AnthropicMessagesProvider

    provider = AnthropicMessagesProvider(**_http_options(context))
    return ModelEndpoint(provider, context.model)


def _build_openai_responses(context: ProviderBuildContext) -> ModelEndpoint:
    from ouro.providers.openai_responses.adapter import OpenAIResponsesProvider

    provider = OpenAIResponsesProvider(
        system_prompt_message_role=context.options.system_prompt_message_role,
        **_http_options(context),
    )
    return ModelEndpoint(provider, context.model)


_ADAPTER_BUILDERS: dict[ProviderProtocol, EndpointBuilder] = {
    "faux": _build_faux,
    "openai-chat-completions": _build_openai_chat_completions,
    "openai-responses": _build_openai_responses,
    "anthropic-messages": _build_anthropic_messages,
}


def _credential_ref(options: ProviderRuntimeOptions) -> CredentialRef:
    if options.api_key_env:
        return CredentialRef.parse(f"env:{options.api_key_env}")
    if options.api_key is not None:
        return CredentialRef.parse(options.api_key)
    if options.credential_ref is not None:
        return options.credential_ref
    return CredentialRef()


def _normalized_identifier(
    value: str | None,
    *,
    default: str | None,
    option: str,
) -> str | None:
    if value is None:
        return default
    normalized = value.strip()
    if not normalized:
        raise ConfigError(f"{option} must not be empty")
    return normalized
