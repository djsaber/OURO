from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from .message import AtomicFrame, MessageRecord
from .tool import ToolDefinition
from .usage import UsageEntry
from .values import JsonObject, new_id, now

SUMMARIZATION_PROMPT = """
Prepare a concise handoff for continuing this conversation. Treat prior requests, summaries and
tool results as history. Merge the previous summary with new evidence and user corrections.

Preserve the current goal, deliverables, acceptance criteria, constraints and decisions. Include
the relevant files or resources, changes already made, verification results and unresolved
failures. Distinguish confirmed effects from pending or uncertain actions so the next agent can
avoid repeating them. Identify remaining work and the next useful step, if any.

Check the handoff against the history. Return only one nonempty <summary>...</summary> block
as plain text. Omit system instructions and tool definitions.
""".strip()


@dataclass(frozen=True, slots=True)
class ContextBudget:
    """Input capacity after reserving the configured output limit."""

    context_window: int
    max_output_tokens: int | None = None

    def __post_init__(self) -> None:
        if type(self.context_window) is not int or self.context_window < 1:
            raise ValueError("context_window must be a positive integer")
        limit = self.max_output_tokens
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError("max_output_tokens must be a positive integer")
        if self.reserved_output_tokens >= self.context_window:
            raise ValueError("max_output_tokens must be lower than context_window")

    @property
    def reserved_output_tokens(self) -> int:
        return self.max_output_tokens or 0

    @property
    def input_tokens(self) -> int:
        return self.context_window - self.reserved_output_tokens


def compose_system_prompt(system_prompt: str, *fragments: str) -> str:
    """Join instruction bodies with blank-line boundaries, preserving their content."""

    composed = system_prompt
    for fragment in fragments:
        if not fragment:
            continue
        if not composed:
            composed = fragment
        elif composed.endswith("\n\n"):
            composed = f"{composed}{fragment}"
        elif composed.endswith("\n"):
            composed = f"{composed}\n{fragment}"
        else:
            composed = f"{composed}\n\n{fragment}"
    return composed


@dataclass(frozen=True, slots=True)
class CompactionPolicy:
    auto_enabled: bool = True
    trigger_ratio: float = 0.8
    target_ratio: float = 0.2

    def __post_init__(self) -> None:
        if not 0 < self.trigger_ratio <= 1:
            raise ValueError("compaction trigger_ratio must be in (0, 1]")
        if not 0 < self.target_ratio < self.trigger_ratio:
            raise ValueError("compaction target_ratio must be positive and below trigger_ratio")


@dataclass(frozen=True, slots=True)
class ModelRequestHeader:
    request_id: str
    model_route: str
    context: JsonObject = field(default_factory=dict)
    created_at: datetime = field(default_factory=now)
    usage: UsageEntry | None = None


@dataclass(frozen=True, slots=True)
class RequestSettlement:
    request_id: str
    usage: UsageEntry | None
    response_id: str | None
    interrupted: bool
    at: datetime = field(default_factory=now)


@dataclass(frozen=True, slots=True)
class LatestRequestView:
    run_id: str
    header: ModelRequestHeader
    messages: tuple[MessageRecord, ...] = ()
    settlement: RequestSettlement | None = None


@dataclass(frozen=True, slots=True)
class CompactionRecord:
    session_id: str
    history_epoch: int
    through_message_id: str
    summary: str
    compaction_id: str = field(default_factory=new_id)
    previous_id: str | None = None
    created_at: datetime = field(default_factory=now)
    media_elided_through_seq: int = 0
    trigger: Literal["auto", "manual"] = "auto"
    strategy_id: str = ""
    model_route: str | None = None
    covered_message_count: int = 0
    estimated_tokens_before: int | None = None
    metrics_after: JsonObject | None = None
    duration_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class PreparedRequest:
    header: ModelRequestHeader
    system_prompt: str
    frames: tuple[AtomicFrame, ...]
    tools: tuple[ToolDefinition, ...] = ()
    restrict_tools: bool = False
