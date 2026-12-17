"""Explicit, immutable facts supplied for one model invocation."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from .usage import BillingMode

REQUEST_CONTEXT_KEYS = frozenset(
    {
        "session.id",
        "run.id",
        "provider.id",
        "endpoint.id",
        "model.id",
        "request.purpose",
        "request.id",
        "plugin.id",
    }
)


@dataclass(frozen=True)
class ProviderRequestContext:
    values: Mapping[str, str] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if any(key not in REQUEST_CONTEXT_KEYS for key in self.values):
            raise ValueError("unregistered request context key")
        if any(not isinstance(value, str) or not value for value in self.values.values()):
            raise ValueError("request context values must be nonempty strings")
        object.__setattr__(self, "values", MappingProxyType(dict(self.values)))


@dataclass(frozen=True)
class ProviderRequestPolicy:
    """Trusted service capabilities and error classification for a provider request."""

    quota_error_codes: frozenset[str] = frozenset()
    billing_mode: BillingMode = "unknown"
    supports_output_limit: bool = True


@dataclass(slots=True)
class ProviderRetryPolicy:
    """Bounded retry intervals for transient provider transport failures."""

    max_attempts: int = 5
    initial_backoff_seconds: float = 1.0
    max_backoff_seconds: float = 8.0
    backoff_multiplier: float = 2.0

    def __post_init__(self) -> None:
        if not 1 <= self.max_attempts <= 10:
            raise ValueError("max_attempts must be between 1 and 10")
        if not 0 <= self.initial_backoff_seconds <= 60:
            raise ValueError("initial_backoff_seconds must be between 0 and 60")
        if not 0 <= self.max_backoff_seconds <= 300:
            raise ValueError("max_backoff_seconds must be between 0 and 300")
        if not 1 <= self.backoff_multiplier <= 10:
            raise ValueError("backoff_multiplier must be between 1 and 10")
        if self.initial_backoff_seconds > self.max_backoff_seconds:
            raise ValueError("initial_backoff_seconds must not exceed max_backoff_seconds")

    def delay_before_attempt(self, attempt: int) -> float:
        if attempt < 2:
            raise ValueError("retry attempt must be at least 2")
        delay = self.initial_backoff_seconds * self.backoff_multiplier ** (attempt - 2)
        return min(delay, self.max_backoff_seconds)
