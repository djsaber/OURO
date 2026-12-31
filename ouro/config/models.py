"""Model availability and reasoning views for application consumers."""

from __future__ import annotations

from pydantic import Field

from ouro.config.provider_models import (
    BUILTIN_FAUX_PROVIDER_ID,
    ProviderConfig,
    ProviderEndpointConfig,
)
from ouro.config.providers.manager import ProviderConfigManager
from ouro.kernel.context import ContextBudget
from ouro.kernel.errors import ConfigError
from ouro.kernel.reasoning import ReasoningCapability, ReasoningRequest, resolve_reasoning
from ouro.serialization import OuroModel


class AvailableModel(OuroModel):
    """Stable model route plus the capabilities needed by interface controls."""

    key: str
    provider_id: str
    provider_display_name: str | None = None
    endpoint_id: str
    model_id: str
    display_name: str | None = None
    temperature: float | None = None
    context_window: int = Field(default=128_000, ge=1)
    max_output_tokens: int | None = Field(default=None, ge=1, strict=True)
    reasoning: ReasoningCapability = Field(default_factory=ReasoningCapability)

    @staticmethod
    def is_offline_route(route: str) -> bool:
        return route.partition("/")[0] == BUILTIN_FAUX_PROVIDER_ID

    @property
    def is_offline(self) -> bool:
        return self.provider_id == BUILTIN_FAUX_PROVIDER_ID

    @property
    def context_budget(self) -> ContextBudget:
        return ContextBudget(
            context_window=self.context_window, max_output_tokens=self.max_output_tokens
        )


class ModelReasoningState(OuroModel):
    """Endpoint capability and resolved Session intent exposed to interface layers."""

    model: AvailableModel
    capability: ReasoningCapability
    requested: ReasoningRequest
    effective: ReasoningRequest


def endpoint_model(provider: ProviderConfig, endpoint: ProviderEndpointConfig) -> AvailableModel:
    return AvailableModel(
        key=f"{provider.provider_id}/{endpoint.endpoint_id}",
        provider_id=provider.provider_id,
        provider_display_name=provider.display_name,
        endpoint_id=endpoint.endpoint_id,
        model_id=endpoint.model_id,
        display_name=endpoint.display_name,
        temperature=endpoint.temperature,
        context_window=endpoint.context_window,
        max_output_tokens=endpoint.max_output_tokens,
        reasoning=endpoint.reasoning.capability,
    )


class ModelCatalog:
    """Project configured routes and their reasoning controls for local hosts."""

    def __init__(self, providers: ProviderConfigManager) -> None:
        self.providers = providers

    def available_models(self) -> tuple[AvailableModel, ...]:
        return tuple(
            sorted(
                (
                    endpoint_model(p, e)
                    for p in self.providers.snapshot(include_builtin=False).providers
                    if p.enabled
                    for e in p.endpoints
                ),
                key=lambda model: model.key,
            )
        )

    def current_model(self) -> AvailableModel:
        provider = self.providers.default_provider()
        endpoint = provider.endpoint()
        if endpoint is None or not provider.enabled:
            raise ConfigError("The default model endpoint is unavailable")
        return endpoint_model(provider, endpoint)

    def configured_default_model(self) -> AvailableModel:
        return self.resolve_model(self.providers.require_default_route())

    def resolve_model(self, selector: str) -> AvailableModel:
        if selector == "default":
            return self.current_model()
        owner, _, name = selector.partition("/")
        provider = self.providers.get_provider(owner)
        if provider and provider.enabled and name and (endpoint := provider.endpoint(name)):
            return endpoint_model(provider, endpoint)
        raise ConfigError(f"model not found: {selector}")

    def model_reasoning(
        self, selector: str | None, request: ReasoningRequest
    ) -> ModelReasoningState:
        model = self.resolve_model(selector) if selector else self.current_model()
        try:
            resolved = resolve_reasoning(model.reasoning, request)
        except ValueError as exc:
            raise ConfigError(f"reasoning setting is not supported by {model.key}: {exc}") from exc
        return ModelReasoningState(
            model=model, capability=model.reasoning, requested=request, effective=resolved.effective
        )
