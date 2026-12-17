from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Event
from typing import TYPE_CHECKING

from ouro.auth.contracts import AuthError, CommitGuard
from ouro.auth.credentials import CredentialService
from ouro.auth.driver_contracts import AuthDriver
from ouro.auth.drivers.openai_codex import OpenAICodexDriver
from ouro.auth.managed_requests import ManagedRequestAuthenticator, RequestTarget
from ouro.auth.operations import ProviderAuthBinding
from ouro.config.file import ConfigMutationTimeout
from ouro.config.provider_models import (
    SUPPORTED_PROVIDER_TYPES,
    ProviderConfig,
    ProviderRuntimeOptions,
    provider_type_spec,
    resolve_provider_connection,
)
from ouro.config.providers.manager import ProviderConfigManager
from ouro.kernel.errors import ConfigError
from ouro.kernel.request_context import ProviderRequestPolicy

if TYPE_CHECKING:
    from ouro.serialization.provider import RuntimeAdapter

type AdapterBuilder = Callable[[ProviderRuntimeOptions], RuntimeAdapter]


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
    static_builder: AdapterBuilder | None = None,
) -> AdapterBuilder:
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

    def build(options: ProviderRuntimeOptions) -> RuntimeAdapter:
        from ouro.providers import build_runtime_adapter

        policy = policy_by_id.get(options.service_policy or "")
        if options.service_policy is not None and policy is None:
            raise ConfigError("provider service registration is unavailable")
        if options.auth_driver in (None, "static"):
            if policy is not None:
                return build_runtime_adapter(options, request_policy=policy.requests)
            if static_builder is not None:
                return static_builder(options)
            return build_runtime_adapter(options)
        driver = driver_by_id.get(options.auth_driver)
        if driver is None or policy is None:
            raise ConfigError("managed authentication registration is unavailable")
        ref = options.credential_ref
        if ref is None or ref.type != "managed" or ref.name is None:
            raise ConfigError("managed authentication requires a credential reference")
        authenticator = ManagedRequestAuthenticator(
            credentials, ref.name, driver, service_id=policy.policy_id, targets=policy.targets
        )
        return build_runtime_adapter(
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
