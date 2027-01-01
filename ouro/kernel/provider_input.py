"""Model-visible values and the projection from durable history."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Literal, cast

from .content import (
    AudioContent,
    ContentPart,
    ImageContent,
    MediaContent,
    TextContent,
    VideoContent,
)
from .message import MessageRecord, MessageRole
from .semantics import (
    MessageSemantics,
    escape_semantic_envelope_delimiters,
    render_semantic_envelope,
)
from .tool import ToolDefinition
from .values import Json, new_id


def provider_tool(tool: ToolDefinition) -> dict[str, Any]:
    description = tool.description
    if tool.batch_behavior == "exclusive":
        description += "\n\nCall this tool alone. If combined with other calls, none execute."
    return {
        "name": tool.name,
        "description": description,
        "parameters_schema": tool.parameters_schema,
    }


def provider_order(messages: tuple[MessageRecord, ...]) -> tuple[MessageRecord, ...]:
    """Keep model tool receipts adjacent to their request in provider input."""
    visible: list[MessageRecord] = []
    deferred: list[MessageRecord] = []
    pending: set[tuple[str | None, str | None, str]] = set()
    for message in messages:
        blocks = message.content if isinstance(message.content, list) else ()
        receipts = {
            (message.run_id, message.turn_id, identity)
            for block in blocks
            if block["type"] == "tool_result"
            and block.get("producer", "model") == "model"
            and isinstance(identity := block["tool_call_id"], str)
        }
        if pending and not receipts.intersection(pending):
            deferred.append(message)
            continue
        visible.append(message)
        if receipts:
            pending.difference_update(receipts)
            if not pending:
                visible.extend(deferred)
                deferred.clear()
        elif message.role == "assistant":
            pending.update(
                (message.run_id, message.turn_id, identity)
                for block in blocks
                if block["type"] == "tool_call"
                and isinstance(identity := block["tool_call_id"], str)
            )
    return tuple((*visible, *deferred))


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolCallRequest:
    id: str = field(default_factory=lambda: new_id("tool"))
    name: str
    arguments: Json = field(default_factory=dict)
    source_index: int = 0

    @property
    def named_arguments(self) -> dict[str, Json]:
        return self.arguments if isinstance(self.arguments, dict) else {}

    @property
    def tool_call_id(self) -> str:
        return self.id

    @property
    def tool_name(self) -> str:
        return self.name


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolCallProducer:
    kind: Literal["model", "driver"] = "model"
    driver_id: str | None = None

    def __post_init__(self) -> None:
        if (self.kind == "driver") != bool(self.driver_id):
            raise ValueError("only Driver tool calls require a Driver identity")


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolResultReference:
    tool_call_id: str
    tool_name: str
    is_error: bool = False
    producer: ToolCallProducer = field(default_factory=ToolCallProducer)


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderContinuationArtifact:
    """Protocol replay data, separate from canonical conversation facts.

    Core persists opaque blocks; the target codec decides replay compatibility.
    Incompatible routes continue from canonical content and complete tool frames.
    Retained response data is independent of its Run's execution authority.
    """

    provider_id: str
    protocol: str
    model_id: str
    blocks: tuple[dict[str, Any], ...]

    def __post_init__(self) -> None:
        if not self.provider_id.strip() or not self.protocol.strip() or not self.model_id.strip():
            raise ValueError("provider continuation identity must not be empty")
        if not self.blocks:
            raise ValueError("provider continuation must contain at least one opaque block")

    def matches(self, *, provider_id: str, protocol: str, model_id: str) -> bool:
        return (
            self.provider_id == provider_id
            and self.protocol == protocol
            and self.model_id == model_id
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelMessage(MessageSemantics):
    """Provider-neutral message containing only model-visible semantics.

    Canonical ``MessageRecord`` identity, persistence metadata and resource
    references deliberately stop at the context projection boundary.
    """

    role: MessageRole
    content: list[ContentPart] = field(default_factory=list)
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    tool_result: ToolResultReference | None = None
    reasoning_content: str = ""
    provider_continuation: ProviderContinuationArtifact | None = None

    def __post_init__(self) -> None:
        if self.tool_calls and self.role != "assistant":
            raise ValueError("only assistant model messages may contain tool_calls")
        if self.tool_result is not None and self.role != "tool_result":
            raise ValueError("only tool_result model messages may contain tool_result")
        if (self.reasoning_content or self.provider_continuation is not None) and (
            self.role != "assistant"
        ):
            raise ValueError("only assistant model messages may contain reasoning state")
        MessageSemantics.__post_init__(self)

    @classmethod
    def text(
        cls,
        *,
        role: MessageRole,
        text: str,
        semantic_tag: str | None = None,
        semantic_attributes: dict[str, str] | None = None,
    ) -> ModelMessage:
        return cls(
            role=role,
            content=[TextContent(text=text)],
            semantic_tag=semantic_tag,
            semantic_attributes=semantic_attributes or {},
        )

    @property
    def text_content(self) -> str:
        return "".join(block.text for block in self.content if isinstance(block, TextContent))


def render_skill(
    name: str, source: str, location: str, base_directory: str, instructions: str
) -> str:
    attributes = {
        "name": name,
        "source": source,
        "location": location,
        "base-directory": base_directory,
    }
    rendered = render_semantic_envelope(instructions, "activated-skill", attributes)
    return (
        "The user explicitly activated this skill. Follow its instructions for this "
        f"request.\n\n{rendered}\n\n"
    )


def content_part(block: dict[str, Any]) -> ContentPart:
    match block["type"]:
        case "text":
            return TextContent(text=block["text"])
        case "skill_activation":
            return TextContent(
                text=render_skill(
                    block["name"],
                    block["source"],
                    block["location"],
                    block["base_directory"],
                    block["instructions"],
                )
            )
        case "image" | "audio" | "video" as kind:
            media = {"image": ImageContent, "audio": AudioContent, "video": VideoContent}[kind]
            return media(
                uri=block.get("uri", ""),
                resource_id=block.get("resource_id"),
                uri_prefix=block.get("uri_prefix"),
                media_type=block.get("media_type", ""),
            )
        case _:
            raise ValueError(f"invalid content type: {block['type']}")


def split_message(message: MessageRecord) -> tuple[ModelMessage, list[dict[str, Any]]]:
    """Separate envelope and raw parts so inspection can reference unprojected history."""
    parts: list[dict[str, Any]] = []
    calls: list[ToolCallRequest] = []
    result = None
    if isinstance(message.content, str):
        parts.append({"type": "text", "text": message.content})
    else:
        for item in message.content:
            block: dict[str, Any] = item
            match block["type"]:
                case "tool_call":
                    calls.append(
                        ToolCallRequest(
                            id=block["tool_call_id"],
                            source_index=block.get("index", len(calls)),
                            name=block["name"],
                            arguments=block["arguments"],
                        )
                    )
                case "tool_result":
                    result = ToolResultReference(
                        tool_call_id=block["tool_call_id"],
                        tool_name=block["name"],
                        is_error=block.get("is_error", False),
                        producer=ToolCallProducer(
                            kind=block.get("producer", "model"), driver_id=block.get("driver_id")
                        ),
                    )
                    value = block["result"]
                    body = value.get("content", value) if isinstance(value, dict) else value
                    if isinstance(body, list):
                        parts.extend(b for b in body if isinstance(b, dict))
                    else:
                        text = (
                            body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
                        )
                        parts.append({"type": "text", "text": text})
                case _:
                    parts.append(block)
    replay = message.continuation
    return ModelMessage(
        role=message.role,
        tool_calls=calls,
        tool_result=result,
        semantic_tag=message.meta.semantic_tag,
        semantic_attributes=message.meta.semantic_attributes,
        reasoning_content=message.reasoning_text or "",
        provider_continuation=ProviderContinuationArtifact(**cast(dict[str, Any], replay))
        if replay
        else None,
    ), parts


def model_message(message: MessageRecord) -> ModelMessage:
    model, blocks = split_message(message)
    model.content.extend(content_part(block) for block in blocks)
    return model


def visible_messages(
    message: ModelMessage, *, supports_inline_system_messages: bool = False
) -> tuple[ModelMessage, ...]:
    role: MessageRole = message.role
    if role == "harness":
        role = "system" if supports_inline_system_messages else "user"
    content = message.content
    if tag := message.semantic_tag:
        content = [
            TextContent(text=f"{message.opening_tag()}\n"),
            *(
                TextContent(text=escape_semantic_envelope_delimiters(b.text, tag))
                if isinstance(b, TextContent)
                else b
                for b in content
            ),
            TextContent(text=f"\n</{tag}>"),
        ]
    elif role == message.role:
        return (message,)
    visible = replace(
        message, role=role, content=content, semantic_tag=None, semantic_attributes={}
    )
    if message.role == "harness" and supports_inline_system_messages:
        media: list[ContentPart] = [b for b in content if isinstance(b, MediaContent)]
        if media:
            attachment = ModelMessage(role="user", content=media)
            text: list[ContentPart] = [b for b in content if not isinstance(b, MediaContent)]
            return (attachment, replace(visible, content=text)) if text else (attachment,)
    return (visible,)


def message_fields(message: ModelMessage) -> dict[str, Any]:
    data = asdict(message)
    for item in data["content"]:
        if item.get("uri") == "":
            del item["uri"]
        for key in ("resource_id", "uri_prefix"):
            if item.get(key) is None:
                item.pop(key, None)
    return data


def provider_message(message: MessageRecord) -> dict[str, Any]:
    return message_fields(model_message(message))
