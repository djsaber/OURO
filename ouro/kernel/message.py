from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from .values import JsonObject, new_id, now

type ContentBlock = JsonObject


MessageRole = Literal["system", "user", "assistant", "tool_result", "harness"]
RunMessageKind = Literal["input", "assistant_response", "tool_result"]


def run_message_kind(role: MessageRole, *, supplied: bool) -> RunMessageKind:
    """An accepted input or context delivery can present any native role."""
    if supplied:
        return "input"
    if role == "assistant":
        return "assistant_response"
    if role == "tool_result":
        return "tool_result"
    return "input"


@dataclass(frozen=True, slots=True, kw_only=True)
class MessageMeta:
    semantic_tag: str | None = None
    semantic_attributes: dict[str, str] = field(default_factory=dict)
    session_input_source: str | None = None
    session_input_batch_id: str | None = None
    input_receipt_for: str | None = None
    references: JsonObject = field(default_factory=dict)
    host_source_id: str | None = None
    delegation_id: str | None = None
    upload_blocks: JsonObject = field(default_factory=dict)
    upload_budget: int = 0
    incomplete: bool = False
    model_response: JsonObject | None = None
    mode_context: str | None = None
    owner_id: str | None = None
    session_observations: list[JsonObject] = field(default_factory=list)
    source_message_id: str | None = None
    origin: dict[str, str] | None = None


@dataclass(frozen=True, slots=True)
class MessageRecord:
    role: MessageRole
    content: str | list[ContentBlock]
    message_id: str = field(default_factory=new_id)
    seq: int = 0
    run_id: str | None = None
    turn_id: str | None = None
    reasoning_text: str | None = None
    continuation: JsonObject | None = None
    meta: MessageMeta = field(default_factory=MessageMeta)
    input_id: str | None = None
    resource_ids: tuple[str, ...] = ()
    created_at: datetime = field(default_factory=now)

    def __post_init__(self) -> None:
        if (
            self.role != "user"
            and isinstance(self.content, list)
            and any(block.get("type") == "skill_activation" for block in self.content)
        ):
            raise ValueError("skill activations are only valid on user messages")

    @property
    def has_body(self) -> bool:
        return bool(self.text.strip()) or (
            isinstance(self.content, list) and any(b.get("type") != "text" for b in self.content)
        )

    @property
    def text(self) -> str:
        content = self.content
        if isinstance(content, str):
            return content
        return "".join(
            value
            for block in content
            if block.get("type") == "text" and isinstance(value := block.get("text"), str)
        )


def is_user_input(role: MessageRole, input_id: str | None, meta: MessageMeta) -> bool:
    """A standalone receipt owns the input when there is no separate user body."""
    return role == "user" or (
        role == "harness" and input_id is not None and input_id == meta.input_receipt_for
    )


@dataclass(frozen=True, slots=True)
class RunResult:
    message_id: str | None
    resource_ids: tuple[str, ...]
    had_tool_error: bool = False


@dataclass(frozen=True, slots=True)
class MessagePage:
    messages: tuple[MessageRecord, ...]
    next_before_seq: int | None
    history_epoch: int
    next_after_seq: int | None = None


@dataclass(frozen=True, slots=True)
class ResourceRef:
    resource_id: str
    size: int
    name: str
    media_type: str
    created_at: datetime = field(default_factory=now)
    internal: bool = False


@dataclass(frozen=True, slots=True)
class ResourceCapture:
    ref: ResourceRef
    data: bytes


@dataclass(frozen=True, slots=True)
class AtomicFrame:
    """Messages that must survive context window selection together."""

    messages: tuple[MessageRecord, ...]


def context_frames(messages: tuple[MessageRecord, ...]) -> tuple[AtomicFrame, ...]:
    frames: list[list[MessageRecord]] = []
    pending: set[tuple[str | None, str | None, str]] = set()
    for msg in messages:
        previous = frames[-1][-1] if frames else None
        batch = msg.meta.session_input_batch_id
        user_boundary = (
            msg.role == "user"
            or msg.role == "harness"
            and (msg.input_id is not None or msg.meta.input_receipt_for is not None)
        ) and (not batch or previous is None or batch != previous.meta.session_input_batch_id)
        if (
            previous is None
            or not pending
            and (
                previous.turn_id is not None
                and previous.turn_id != msg.turn_id
                or msg.turn_id is None
                and user_boundary
            )
        ):
            frames.append([])
        frames[-1].append(msg)
        for key, request in exchange_parts(msg):
            if request:
                pending.add(key)
            else:
                pending.discard(key)
    return tuple(AtomicFrame(tuple(frame)) for frame in frames)


type ExchangeKey = tuple[str | None, str | None, str]


def exchange_parts(message: MessageRecord) -> Iterable[tuple[ExchangeKey, bool]]:
    if message.input_id or not isinstance(message.content, list):
        return
    for block in message.content:
        identity = block.get("tool_call_id")
        if not isinstance(identity, str):
            continue
        key = message.run_id, message.turn_id, identity
        if message.role == "assistant" and block.get("type") == "tool_call":
            yield key, True
        elif (
            message.role == "tool_result"
            and block.get("type") == "tool_result"
            and block.get("producer", "model") == "model"
        ):
            yield key, False


def pending_requests(messages: Iterable[MessageRecord]) -> dict[ExchangeKey, MessageRecord]:
    """Subtract only receipts for the same Run, decision and model call, in request order."""
    pending = {}
    for message in messages:
        for key, request in exchange_parts(message):
            if request:
                pending[key] = message
            else:
                pending.pop(key, None)
    return pending
