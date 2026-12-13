from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Literal

GoalStatus = Literal["active", "paused", "blocked", "budget_exhausted", "complete"]
UNFINISHED_GOAL_STATUSES: frozenset[GoalStatus] = frozenset(
    {"active", "paused", "blocked", "budget_exhausted"}
)


@dataclass(frozen=True)
class GoalRecord:
    goal_id: str
    objective: str
    status: GoalStatus
    token_budget: int | None
    created_at: str
    updated_at: str
    report: str | None

    @classmethod
    def from_json(cls, raw: object) -> GoalRecord:
        if not isinstance(raw, dict):
            raise ValueError("Goal record must be an object")
        status = raw.get("status")
        if status not in {*UNFINISHED_GOAL_STATUSES, "complete"}:
            raise ValueError(f"invalid Goal status: {status}")
        budget = raw.get("token_budget")
        if budget is not None and (
            isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0
        ):
            raise ValueError("Goal token_budget must be a positive integer")
        report = raw.get("report")
        return cls(
            goal_id=_required_text(raw.get("goal_id"), name="goal_id"),
            objective=_required_text(raw.get("objective"), name="objective"),
            status=status,
            token_budget=budget,
            created_at=_required_text(raw.get("created_at"), name="created_at"),
            updated_at=_required_text(raw.get("updated_at"), name="updated_at"),
            report=_required_text(report, name="report") if report is not None else None,
        )

    def to_json(self) -> dict[str, object]:
        return asdict(self)

    def to_public(self, *, tokens_used: int | None) -> dict[str, object]:
        remaining = (
            max(self.token_budget - tokens_used, 0)
            if self.token_budget is not None and tokens_used is not None
            else None
        )
        public = self.to_json()
        del public["goal_id"]
        return {**public, "tokens_used": tokens_used, "tokens_remaining": remaining}


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _required_text(value: object, *, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Goal {name} must be non-empty text")
    return value
