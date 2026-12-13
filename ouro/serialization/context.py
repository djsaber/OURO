"""Measured context usage displayed for a provider request."""

from __future__ import annotations

from pydantic import ConfigDict, Field, model_validator

from ouro.kernel.context import ContextBudget
from ouro.serialization import OuroModel


class ContextMetrics(OuroModel):
    """Measured input and request limits; budget indicators are derived facts."""

    model_config = ConfigDict(extra="forbid")

    estimated_input_tokens: int = Field(ge=0)
    estimated_fixed_tokens: int = Field(ge=0)
    budget: ContextBudget | None = None
    estimator_id: str = "builtin.conservative"
    estimator_version: str = "5"

    @model_validator(mode="after")
    def _validate_measurement(self) -> ContextMetrics:
        if self.estimated_fixed_tokens > self.estimated_input_tokens:
            raise ValueError("fixed tokens must not exceed the total input estimate")
        if not self.estimator_id.strip() or not self.estimator_version.strip():
            raise ValueError("context estimator identity must not be empty")
        return self

    @property
    def context_window_tokens(self) -> int | None:
        return self.budget.context_window if self.budget is not None else None

    @property
    def reserved_output_tokens(self) -> int:
        return self.budget.reserved_output_tokens if self.budget is not None else 0

    @property
    def input_budget_tokens(self) -> int | None:
        return self.budget.input_tokens if self.budget is not None else None

    @property
    def estimated_remaining_tokens(self) -> int | None:
        return (
            self.budget.input_tokens - self.estimated_input_tokens
            if self.budget is not None
            else None
        )

    @property
    def estimated_utilization_ratio(self) -> float | None:
        return (
            self.estimated_input_tokens / self.budget.input_tokens
            if self.budget is not None
            else None
        )

    @property
    def over_budget(self) -> bool:
        return self.budget is not None and self.estimated_input_tokens > self.budget.input_tokens

    def with_budget(self, budget: ContextBudget) -> ContextMetrics:
        """Apply another request's capacity without changing the input measurement."""
        return self.model_copy(update={"budget": budget})
