from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import uuid4

type Json = None | bool | int | float | str | list[Json] | dict[str, Json]
type JsonObject = dict[str, Json]


def new_id(prefix: str | None = None) -> str:
    identity = uuid4().hex
    return f"{prefix}_{identity}" if prefix else identity


def now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class ConfigurationIssue:
    path: str
    code: str
    message: str
    children: tuple[ConfigurationIssue, ...] = ()


@dataclass(frozen=True, slots=True)
class DomainEvent:
    kind: str
    session_id: str
    run_id: str | None = None
    payload: JsonObject = field(default_factory=dict)
