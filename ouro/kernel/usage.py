from collections.abc import Collection
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Literal

from .values import now

BillingMode = Literal["unknown", "usage_based", "subscription"]


@dataclass(frozen=True, slots=True)
class UsageEntry:
    request_id: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    session_id: str | None = None
    run_id: str | None = None
    root_session_id: str | None = None
    purpose: Literal["agent", "compaction", "plugin"] = "agent"
    owner_id: str | None = None
    cost_microusd: int | None = None
    occurred_at: datetime = field(default_factory=now)

    endpoint_id: str | None = None
    workspace: str | None = None
    billing_mode: BillingMode = "unknown"
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    run_kind: Literal["agent", "compaction"] | None = None

    def __post_init__(self) -> None:
        if self.purpose in {"agent", "compaction"} and not (
            self.session_id and self.run_id and self.root_session_id
        ):
            raise ValueError("model usage requires session, run and root")
        if self.purpose == "plugin" and (not self.owner_id or self.run_id is not None):
            raise ValueError("extension usage requires owner")
        if (
            min(
                self.input_tokens,
                self.output_tokens,
                self.cache_read_tokens,
                self.cache_write_tokens,
                self.cost_microusd or 0,
            )
            < 0
        ):
            raise ValueError("negative usage")


@dataclass(frozen=True, slots=True)
class UsageSummary:
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_microusd: int | None = None
    priced_requests: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    billing_modes: tuple[str, ...] = ()

    @classmethod
    def combine(cls, groups: Collection[UsageSummary]) -> UsageSummary:
        priced = sum(g.priced_requests for g in groups)
        return cls(
            sum(g.requests for g in groups),
            sum(g.input_tokens for g in groups),
            sum(g.output_tokens for g in groups),
            sum(g.cost_microusd or 0 for g in groups) if priced else None,
            priced,
            sum(g.cache_read_tokens for g in groups),
            sum(g.cache_write_tokens for g in groups),
            tuple(sorted({mode for g in groups for mode in g.billing_modes})),
        )


@dataclass(frozen=True, slots=True)
class RunConsumption:
    rounds: int
    input_tokens: int
    output_tokens: int
    usage_known: bool


@dataclass(frozen=True, slots=True)
class UsageQuery:
    start: datetime | None = None
    end: datetime | None = None
    provider: str | None = None
    group_by: Literal["model", "date"] = "model"


@dataclass(frozen=True, slots=True)
class UsageReport:
    totals: UsageSummary
    by_model: dict[tuple[str, str], UsageSummary] = field(default_factory=dict)
    by_day: dict[str, UsageSummary] = field(default_factory=dict)


type UsageDimension = Literal[
    "date",
    "provider",
    "endpoint",
    "model",
    "workspace",
    "session",
    "run",
    "purpose",
    "plugin",
    "billing_mode",
]


@dataclass(frozen=True, slots=True)
class UsageSelection:
    start: datetime | None = None
    end: datetime | None = None
    matches: dict[UsageDimension, tuple[str, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.start and self.end and self.start >= self.end:
            raise ValueError("occurred_from must be earlier than occurred_to")


@dataclass(frozen=True, slots=True)
class BilledUsage:
    entry_id: str
    entry: UsageEntry
    revision: int = 1
    modified_at: datetime | None = None
    note: str | None = None


@dataclass(frozen=True, slots=True)
class UsageAuditEvent:
    sequence: int
    kind: Literal["record", "replace", "reset"]
    recorded_at: datetime
    note: str | None
    entry: BilledUsage | None = None
    selection: UsageSelection | None = None


@dataclass(frozen=True, slots=True)
class UsagePage[T, C]:
    rows: tuple[T, ...]
    count: int
    next_cursor: C | None


@dataclass(frozen=True, slots=True)
class UsageBreakdown:
    totals: UsageSummary
    groups: dict[tuple[str | None, ...], UsageSummary] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class UsageCorrection:
    note: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    cost_microusd: int | None = None
    clear_cost: bool = False

    def apply(self, current: BilledUsage, at: datetime) -> BilledUsage:
        note = self.note.strip()
        if not note:
            raise ValueError("a modification note is required")
        if self.clear_cost and self.cost_microusd is not None:
            raise ValueError("estimated cost and clear cost are mutually exclusive")
        changes = {
            name: value
            for name in (
                "input_tokens",
                "output_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "cost_microusd",
            )
            if (value := getattr(self, name)) is not None
        }
        if self.clear_cost:
            changes["cost_microusd"] = None
        if not changes:
            raise ValueError("at least one usage value must be supplied")
        return BilledUsage(
            current.entry_id, replace(current.entry, **changes), current.revision + 1, at, note
        )
