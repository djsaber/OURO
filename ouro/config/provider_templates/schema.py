"""Validated provider preset contract, independent of the built-in catalog."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import ConfigDict, Field, ValidationError, field_validator, model_validator

from ouro.config.credentials import CredentialRef
from ouro.config.endpoints import ProviderEndpointConfig
from ouro.config.provider_headers import ProviderHeaderValue, parse_provider_headers
from ouro.config.provider_models import (
    ProviderConfig,
    ProviderProtocol,
    ProviderTemplateBinding,
    ProviderTemplateEndpointBinding,
    ProviderTemplateOrigin,
    ProviderType,
    resolve_provider_connection,
    validate_media_protocol_compatibility,
    validate_reasoning_protocol_compatibility,
    validate_system_prompt_message_role,
)
from ouro.kernel.errors import ConfigError
from ouro.kernel.request_context import ProviderRetryPolicy
from ouro.kernel.values import new_id
from ouro.serialization import OuroModel


class ProviderTemplate(OuroModel):
    """A reviewed provider configuration preset with callable model endpoints."""

    model_config = ConfigDict(frozen=True)

    template_id: str
    display_name: str
    description: str
    provider_type: ProviderType
    protocol: ProviderProtocol
    auth_driver: str = "static"
    credential_env: str | None = None
    base_url: str
    api_path: str
    headers: dict[str, ProviderHeaderValue] = Field(default_factory=dict, repr=False)
    default_endpoint: str
    endpoints: tuple[ProviderEndpointConfig, ...]
    documentation_url: str
    verified_on: str
    revision: int = Field(default=1, ge=1)

    _validate_headers = field_validator("headers", mode="before")(parse_provider_headers)

    @field_validator("template_id", "display_name", "default_endpoint")
    @classmethod
    def _require_identifier(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("must not be empty")
        return normalized

    @field_validator("credential_env")
    @classmethod
    def _validate_credential_env(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return cls._require_identifier(value)

    @model_validator(mode="after")
    def _validate_endpoint_registry(self) -> ProviderTemplate:
        resolve_provider_connection(self.provider_type, self.protocol, self.auth_driver)
        if self.auth_driver != "static" and self.credential_env is not None:
            raise ValueError("managed templates cannot declare credential_env")
        if self.protocol == "faux" and self.headers:
            raise ValueError("faux protocol does not accept HTTP headers")
        endpoint_ids = [endpoint.endpoint_id for endpoint in self.endpoints]
        if not endpoint_ids:
            raise ValueError("provider template must contain at least one endpoint")
        if len(set(endpoint_ids)) != len(endpoint_ids):
            raise ValueError("provider template endpoint ids must be unique")
        if self.default_endpoint not in endpoint_ids:
            raise ValueError(f"default endpoint not found: {self.default_endpoint}")
        for endpoint in self.endpoints:
            validate_system_prompt_message_role(self.protocol, endpoint.system_prompt_message_role)
            validate_reasoning_protocol_compatibility(
                self.protocol, endpoint.reasoning, endpoint.reasoning_text_field
            )
            validate_media_protocol_compatibility(
                self.protocol,
                supports_image_input=endpoint.supports_image_input,
                supports_audio_input=endpoint.supports_audio_input,
                supports_video_input=endpoint.supports_video_input,
            )
        return self

    def endpoint(self, endpoint_id: str | None = None) -> ProviderEndpointConfig:
        target = endpoint_id or self.default_endpoint
        endpoint = next(
            (item for item in self.endpoints if item.endpoint_id == target),
            None,
        )
        if endpoint is None:
            raise ConfigError(f"provider template endpoint not found: {self.template_id}/{target}")
        return endpoint

    def instantiate(
        self,
        provider_id: str,
        *,
        credential_ref: CredentialRef,
        endpoint_ids: Mapping[str, str] | None = None,
        origin: ProviderTemplateOrigin = "inline",
        display_name: str | None = None,
        model_id: str | None = None,
        auth_driver: str | None = None,
        base_url: str | None = None,
        api_path: str | None = None,
        enabled: bool | None = None,
        timeout_seconds: float | None = None,
        retry_policy: ProviderRetryPolicy | None = None,
        headers: Mapping[str, Any] | None = None,
        provider_options: Mapping[str, Any] | None = None,
    ) -> ProviderConfig:
        """Build the provider and its bindings from the same template endpoints."""
        known_ids = endpoint_ids or {}
        endpoints: dict[str, ProviderEndpointConfig] = {}
        try:
            for endpoint in self.endpoints:
                key = endpoint.endpoint_id
                values = endpoint.model_dump()
                values["endpoint_id"] = known_ids.get(key) or new_id("endpoint")
                if key == self.default_endpoint and model_id is not None:
                    values["model_id"] = model_id
                endpoints[key] = ProviderEndpointConfig.model_validate(values)

            return ProviderConfig(
                provider_id=provider_id,
                display_name=display_name or self.display_name,
                provider_type=self.provider_type,
                protocol=self.protocol,
                auth_driver=auth_driver if auth_driver is not None else self.auth_driver,
                credential_ref=credential_ref,
                default_endpoint=endpoints[self.default_endpoint].endpoint_id,
                endpoints=tuple(sorted(endpoints.values(), key=lambda item: item.endpoint_id)),
                base_url=base_url if base_url is not None else self.base_url,
                api_path=api_path if api_path is not None else self.api_path,
                enabled=enabled if enabled is not None else True,
                timeout_seconds=timeout_seconds if timeout_seconds is not None else 60.0,
                retry_policy=retry_policy or ProviderRetryPolicy(),
                headers=dict(headers) if headers is not None else dict(self.headers),
                extra=dict(provider_options or {}),
                template=ProviderTemplateBinding(
                    template_id=self.template_id,
                    origin=origin,
                    revision=self.revision,
                    endpoints=tuple(
                        ProviderTemplateEndpointBinding(
                            template_endpoint_id=key, configured_endpoint_id=item.endpoint_id
                        )
                        for key, item in endpoints.items()
                    ),
                ),
            )
        except ValidationError as exc:
            raise ConfigError(f"invalid provider template config: {exc}") from exc
