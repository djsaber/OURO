import hashlib
import json
import secrets
from collections.abc import Callable, Generator, Mapping
from contextlib import AsyncExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any

from ouro.auth.contracts import AuthError, CommitGuard
from ouro.auth.credentials import CredentialService
from ouro.auth.driver_contracts import AuthDriver
from ouro.auth.drivers.openai_codex import OpenAICodexDriver
from ouro.auth.managed_requests import ManagedRequestAuthenticator, RequestTarget
from ouro.auth.operations import ProviderAuthBinding
from ouro.config.credentials import CredentialResolver
from ouro.config.file import ConfigMutationTimeout
from ouro.config.provider_models import (
    SUPPORTED_PROVIDER_TYPES,
    ProviderConfig,
    ProviderRuntimeOptions,
    is_plugin_protocol,
    provider_type_spec,
    resolve_provider_connection,
)
from ouro.config.providers.manager import ProviderConfigManager
from ouro.config.providers.runtime import (
    model_metadata,
    runtime_credential,
    validate_runtime_options,
)
from ouro.config.reasoning import REASONING_REQUEST
from ouro.kernel.errors import ConfigError
from ouro.kernel.ports.provider import ModelMetadata, ModelProviderBuilder, ModelProviderFactory
from ouro.kernel.request_context import ProviderRequestPolicy
from ouro.kernel.values import JsonObject

if TYPE_CHECKING:
    from ouro.kernel.ports.provider import ModelEndpoint

type EndpointBuilder = Callable[[ProviderRuntimeOptions], ModelEndpoint]


@dataclass(frozen=True)
class ProviderServicePolicy:
    """Trusted service registration, never loaded from user request_options."""

    policy_id: str
    targets: tuple[RequestTarget, ...]
    requests: ProviderRequestPolicy = ProviderRequestPolicy()

    def __post_init__(self) -> None:
        if not self.policy_id or not self.targets:
            raise ValueError("service registration requires an id and allowed targets")


BUILTIN_SERVICE_POLICIES = (
    ProviderServicePolicy(
        "openai-codex",
        (RequestTarget("https://chatgpt.com", "/backend-api/codex/responses"),),
        ProviderRequestPolicy(billing_mode="subscription", supports_output_limit=False),
    ),
)


def local_auth_drivers(additional: tuple[AuthDriver, ...]) -> tuple[AuthDriver, ...]:
    return (OpenAICodexDriver(client_id="app_EMoamEEZ73f0CkXaXp7hrann"), *additional)


def authenticated_adapter_builder(
    credentials: CredentialService,
    drivers: tuple[AuthDriver, ...],
    policies: tuple[ProviderServicePolicy, ...],
    *,
    static_builder: EndpointBuilder | None = None,
) -> EndpointBuilder:
    driver_by_id = {driver.descriptor.driver_id: driver for driver in drivers}
    policy_by_id = {policy.policy_id: policy for policy in policies}
    if len(driver_by_id) != len(drivers) or len(policy_by_id) != len(policies):
        raise ConfigError("authentication and service registrations must have unique ids")
    for provider_type in SUPPORTED_PROVIDER_TYPES:
        spec = provider_type_spec(provider_type)
        for connection in spec.connections:
            if connection.auth_driver != "static" and connection.auth_driver not in driver_by_id:
                raise ConfigError(
                    f"authentication driver is not registered: {connection.auth_driver}"
                )
            if (
                connection.service_policy is not None
                and connection.service_policy not in policy_by_id
            ):
                raise ConfigError(
                    f"provider service policy is not registered: {connection.service_policy}"
                )

    def build(options: ProviderRuntimeOptions) -> ModelEndpoint:
        from ouro.providers.factory import build_model_endpoint

        policy = policy_by_id.get(options.service_policy or "")
        if options.service_policy is not None and policy is None:
            raise ConfigError("provider service registration is unavailable")
        if options.auth_driver in (None, "static"):
            if policy is not None:
                return build_model_endpoint(options, request_policy=policy.requests)
            if static_builder is not None:
                validate_runtime_options(options)
                return static_builder(options)
            return build_model_endpoint(options)
        driver = driver_by_id.get(options.auth_driver)
        if driver is None or policy is None:
            raise ConfigError("managed authentication registration is unavailable")
        ref = options.credential_ref
        if ref is None or ref.type != "managed" or ref.name is None:
            raise ConfigError("managed authentication requires a credential reference")
        authenticator = ManagedRequestAuthenticator(
            credentials, ref.name, driver, service_id=policy.policy_id, targets=policy.targets
        )
        return build_model_endpoint(
            options, authenticator=authenticator, request_policy=policy.requests
        )

    return build


def _provider_target(provider: ProviderConfig) -> tuple:
    connection = resolve_provider_connection(
        provider.provider_type, provider.protocol, provider.auth_driver
    )
    return (
        provider.provider_type,
        provider.protocol,
        provider.auth_driver,
        provider.credential_ref.name,
        provider.credential_ref.type,
        connection.service_policy,
        provider.base_url,
        provider.api_path,
        tuple(
            sorted(
                (e.endpoint_id, e.base_url, e.api_path)
                for e in provider.endpoints
                if e.base_url is not None or e.api_path is not None
            )
        ),
    )


def provider_bindings(config: ProviderConfigManager) -> tuple[ProviderAuthBinding, ...]:
    try:
        return tuple(
            ProviderAuthBinding(
                p.provider_id,
                p.auth_driver,
                p.credential_ref.name if p.credential_ref.type == "managed" else None,
                _binding_guard(config, p.provider_id, _provider_target(p)),
            )
            for p in config.snapshot().providers
        )
    except ConfigError:
        raise AuthError("authorization_configuration_error") from None


def _binding_guard(config: ProviderConfigManager, provider_id: str, expected: tuple) -> CommitGuard:
    @contextmanager
    def guard(*, timeout: float, cancel_event: Event) -> Generator[None]:
        try:
            with config.mutation(timeout=timeout, cancel_event=cancel_event):
                current = config.get_provider(provider_id)
                if current is None or _provider_target(current) != expected:
                    raise AuthError("credential_conflict")
                yield
        except ConfigMutationTimeout:
            raise AuthError("credential_lock_timeout") from None
        except ConfigError:
            raise AuthError("authorization_configuration_error") from None

    return guard


def _request_model(model: ModelMetadata, request: JsonObject) -> ModelMetadata:
    reasoning = request.get("reasoning")
    overrides: dict[str, Any] = {
        k: request[k] for k in ("temperature", "max_output_tokens") if k in request
    }
    if reasoning:
        overrides["reasoning_request"] = REASONING_REQUEST.validate_python(reasoning)
    return replace(model, **overrides) if overrides else model


class ConfiguredProviders:
    """Resolve configured model routes and cache authenticated runtime adapters."""

    def __init__(
        self,
        home: Path,
        *,
        build: EndpointBuilder,
    ) -> None:
        self.endpoints = ProviderConfigManager(home)
        self.build = build
        self.adapters: dict[str, ModelEndpoint] = {}
        self.resources = AsyncExitStack()
        self.key = secrets.token_bytes(32)
        self.invocations: dict[str, tuple[ProviderRuntimeOptions, str | None]] = {}

    def invocation(self, route: str, overrides: JsonObject, prompt: str | None) -> str:
        provider, _, endpoint = route.partition("/")
        values: JsonObject = {}
        if route != "default":
            values["provider_id"] = provider
            if endpoint and "provider_id" not in overrides:
                values["endpoint_id"] = endpoint
        options = ProviderRuntimeOptions.model_validate(values | overrides)
        if prompt is None and options.model_fields_set <= {"provider_id", "endpoint_id"}:
            return "/".join(filter(None, (options.provider_id, options.endpoint_id))) or "default"
        identity = json.dumps(
            [options.model_dump(mode="json", exclude_unset=True), prompt], sort_keys=True
        )
        key = (
            "@invocation/"
            + hashlib.blake2b(identity.encode(), key=self.key, digest_size=16).hexdigest()
        )
        self.invocations[key] = options, prompt
        return key

    def prompt_override(self, route: str | None) -> str | None:
        return (
            self.invocations[route][1] if route in self.invocations and route is not None else None
        )

    def resolve(
        self, route: str, extensions: Mapping[str, ModelProviderBuilder]
    ) -> ModelProviderFactory:
        if (
            route != "default"
            and (direct := extensions.get(route))
            and (is_plugin_protocol(route) or self.endpoints.get_provider(route) is None)
        ):
            model = ModelMetadata(route, route)
            return lambda request: direct(_request_model(model, request), request)
        provider_id, _, endpoint_id = route.partition("/")
        selected = (
            ProviderRuntimeOptions()
            if route == "default"
            else ProviderRuntimeOptions(provider_id=provider_id, endpoint_id=endpoint_id or None)
        )
        if route.startswith("@invocation/"):
            if route not in self.invocations:
                raise ConfigError("Temporary provider options expired when the engine stopped")
            selected, _prompt = self.invocations[route]
        options = self.endpoints.resolve_runtime_options(selected)
        if options.protocol and is_plugin_protocol(options.protocol):
            validate_runtime_options(options)
            factory = extensions.get(options.protocol)
            if factory is None:
                raise ConfigError(f"Provider protocol is unavailable: {options.protocol}")
            config = options.model_dump(
                mode="json", exclude_none=True, exclude={"credential_ref", "api_key_env", "api_key"}
            )
            key_value = CredentialResolver().resolve(runtime_credential(options))
            if key_value is not None:
                config["api_key"] = key_value
            model = model_metadata(
                options,
                provider_id=options.provider_id or provider_id,
                model_id=options.model or route,
                billing_mode="unknown",
            )
            return lambda request: factory(_request_model(model, request), config | request)

        key = options.model_dump_json()
        if key not in self.adapters:
            adapter = self.build(options)
            if close := getattr(adapter.provider, "close", None):
                self.resources.push_async_callback(close)
            self.adapters[key] = adapter
        adapter = self.adapters[key]

        def provider(request: JsonObject) -> ModelEndpoint:
            selected_model = _request_model(adapter.model, request)
            return (
                adapter
                if selected_model is adapter.model
                else replace(adapter, model=selected_model)
            )

        return provider

    async def close(self) -> None:
        await self.resources.aclose()
        self.adapters.clear()
