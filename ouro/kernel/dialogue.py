"""Pure, request-local expansion of tool results without rewriting execution facts."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace

from .content import ContentPart, MediaContent, TextContent
from .provider_input import ModelMessage, visible_messages


def project_provider_messages(
    messages: Iterable[ModelMessage],
    *,
    system_prompt: str,
    contextual_media: bool = False,
    supports_inline_system_messages: bool = False,
) -> tuple[str, list[ModelMessage]]:
    """Place native instructions and expand complete result batches for a protocol encoder."""

    def append_visible(target: list[ModelMessage], original: ModelMessage) -> None:
        for message in visible_messages(
            original, supports_inline_system_messages=supports_inline_system_messages
        ):
            if message.role == "system" and not supports_inline_system_messages:
                if projected:
                    raise ValueError("the endpoint does not support inline system messages")
                if any(not isinstance(part, TextContent) for part in message.content):
                    raise ValueError("system instructions require text content")
                if text := message.text_content:
                    instructions.append(text)
            else:
                target.append(message)

    instructions = [system_prompt] if system_prompt else []
    projected: list[ModelMessage] = []
    context: list[ModelMessage] = []
    for original in messages:
        if original.role != "tool_result":
            projected.extend(context)
            context.clear()
            append_visible(projected, original)
            continue
        message = original
        reference = message.tool_result
        if reference is None:
            raise ValueError("tool_result message is missing its tool result reference")
        content: list[ContentPart] = []
        media: list[ContentPart] = []
        for part in message.content:
            if contextual_media and isinstance(part, MediaContent):
                media.append(part)
                content.append(TextContent(text=f"\nThe {part.type} is included below.\n"))
            else:
                content.append(part)
        attributes = {"tool_name": reference.tool_name, "tool_call_id": reference.tool_call_id}
        if reference.producer.kind == "driver":
            projected.extend(context)
            context.clear()
            append_visible(
                projected,
                ModelMessage(
                    role="harness",
                    semantic_tag="tool-output",
                    semantic_attributes={
                        **attributes,
                        "is_error": "true" if reference.is_error else "false",
                    },
                    content=content + media,
                ),
            )
            continue
        projected.append(replace(message, content=content))
        if media:
            append_visible(
                context,
                ModelMessage(
                    role="harness",
                    semantic_tag="tool-context",
                    semantic_attributes=attributes,
                    content=media,
                ),
            )
    projected.extend(context)
    return "\n\n".join(instructions), projected
