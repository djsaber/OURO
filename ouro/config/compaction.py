from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, TypedDict, Unpack

from pydantic import ConfigDict, Field, field_validator, model_validator

from ouro.config.file import JsonConfigFile
from ouro.config.providers.manager import ProviderConfigManager
from ouro.kernel.context import CompactionPolicy
from ouro.kernel.errors import ConfigError
from ouro.kernel.reasoning import ReasoningRequest
from ouro.serialization import OuroModel


class CompactionModelConfig(OuroModel):
    """Route selection and independent request settings for each summary call."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider_id: str | None = None
    endpoint_id: str | None = None
    use_default_model: bool = False
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_output_tokens: int | None = Field(
        default=None, ge=1, strict=True, description="Leave unset for an automatic summary budget."
    )
    reasoning: ReasoningRequest | None = None

    @field_validator("provider_id", "endpoint_id")
    @classmethod
    def _normalize_optional_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None

    @model_validator(mode="after")
    def _validate_model_options(self) -> CompactionModelConfig:
        if (self.provider_id is None) != (self.endpoint_id is None):
            raise ValueError(
                "compaction model provider_id and endpoint_id must be configured together"
            )
        if self.use_default_model and self.has_dedicated_endpoint:
            raise ValueError("default model cannot be combined with a dedicated endpoint")
        return self

    @property
    def has_dedicated_endpoint(self) -> bool:
        return self.provider_id is not None and self.endpoint_id is not None

    @property
    def has_configured_route(self) -> bool:
        return self.use_default_model or self.has_dedicated_endpoint


class CompactionRequestChanges(TypedDict, total=False):
    temperature: float | None
    max_output_tokens: int | None
    reasoning: ReasoningRequest | None


class CompactionConfig(OuroModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    strategy_id: str = "builtin.llm_summary"
    fallback_strategy_id: str | None = None
    policy: CompactionPolicy = Field(default_factory=CompactionPolicy)
    model: CompactionModelConfig = Field(default_factory=CompactionModelConfig)

    @model_validator(mode="after")
    def _validate_strategy_ids(self) -> CompactionConfig:
        if not self.strategy_id.strip():
            raise ValueError("compaction strategy_id must not be empty")
        if self.fallback_strategy_id is not None and not self.fallback_strategy_id.strip():
            raise ValueError("compaction fallback_strategy_id must not be empty")
        if self.fallback_strategy_id == self.strategy_id:
            raise ValueError("compaction fallback strategy must differ from primary strategy")
        return self


class CompactionConfigManager:
    def __init__(self, root: str | Path | None = None) -> None:
        self.file = JsonConfigFile(root)

    def snapshot(self) -> CompactionConfig:
        return self._parse(self.file.read().get("compaction", {}))

    @staticmethod
    def _parse(raw: object) -> CompactionConfig:
        if not isinstance(raw, dict):
            raise ConfigError("invalid compaction config: expected object")
        try:
            return CompactionConfig.model_validate(raw)
        except ValueError as exc:
            raise ConfigError(f"invalid compaction config: {exc}") from exc

    def update(self, change: Callable[[CompactionConfig], CompactionConfig]) -> CompactionConfig:
        with self.file.edit() as document:
            current = self._parse(document.get("compaction", {}))
            return self._store(document, change(current))

    def set_auto_enabled(self, enabled: bool) -> None:
        # Disabling compaction must still work if its default model is no longer available.
        with self.file.edit() as document:
            section = document.setdefault("compaction", {})
            self._parse(section)
            section.setdefault("policy", {})["auto_enabled"] = enabled

    def save(self, config: CompactionConfig) -> CompactionConfig:
        with self.file.edit() as document:
            return self._store(document, config)

    def _store(self, document: dict[str, Any], config: CompactionConfig) -> CompactionConfig:
        if config.model.use_default_model:
            ProviderConfigManager(self.file.root).require_default_route()
        document["compaction"] = config.model_dump(mode="json", exclude_none=True)
        return config

    def set_model(self, model: CompactionModelConfig) -> CompactionConfig:
        return self.update(lambda config: config.model_copy(update={"model": model}))

    def update_model(
        self,
        *,
        provider_id: str | None = None,
        endpoint_id: str | None = None,
        use_runtime_endpoint: bool = False,
        use_default_model: bool = False,
        clear: bool = False,
        validate: Callable[[CompactionModelConfig], None] | None = None,
        **request: Unpack[CompactionRequestChanges],
    ) -> CompactionConfig:
        """Apply the submitted route and request edits in one configuration transaction."""
        dedicated = provider_id is not None or endpoint_id is not None
        if sum((use_runtime_endpoint, use_default_model, dedicated)) > 1:
            raise ConfigError("select only one compaction model route")
        if clear and (dedicated or use_runtime_endpoint or use_default_model or request):
            raise ConfigError("clear cannot be combined with compaction model options")
        with self.file.mutation():
            document = self.file.read()
            config = self._parse(document.get("compaction", {}))
            model = CompactionModelConfig() if clear else config.model
            updates: dict[str, object] = dict(request)
            if use_runtime_endpoint or use_default_model:
                updates.update(
                    provider_id=None, endpoint_id=None, use_default_model=use_default_model
                )
            elif dedicated:
                updates.update(
                    provider_id=provider_id or model.provider_id,
                    endpoint_id=endpoint_id or model.endpoint_id,
                    use_default_model=False,
                )
            try:
                model = CompactionModelConfig.model_validate({**model.model_dump(), **updates})
            except ValueError as exc:
                raise ConfigError(f"invalid compaction config: {exc}") from exc
            if validate is not None:
                validate(model)
                # A Host validator can edit other settings under the reentrant lock.
                return self.set_model(model)
            updated = self._store(document, config.model_copy(update={"model": model}))
            self.file.write(document)
            return updated
