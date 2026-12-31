from __future__ import annotations

from typing import TypedDict

from pydantic import ConfigDict, Field, field_validator, model_validator

from ouro.kernel.context import BUILTIN_SUMMARY_STRATEGY, CompactionPolicy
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

    strategy_id: str = BUILTIN_SUMMARY_STRATEGY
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
