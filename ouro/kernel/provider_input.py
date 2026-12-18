"""Provider-neutral message and tool fields used for generation and request inspection."""

import json
from typing import Any

from .message import MessageRecord
from .tool import ToolDefinition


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


def provider_message(message: MessageRecord) -> dict[str, Any]:
    content: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    result = None
    role = message.role
    semantic_tag = message.meta.get("semantic_tag")
    attrs = message.meta.get("semantic_attributes")
    attributes = (
        {k: v for k, v in attrs.items() if isinstance(v, str)} if isinstance(attrs, dict) else {}
    )
    for block in (
        [{"type": "text", "text": message.content}]
        if isinstance(message.content, str)
        else message.content
    ):
        kind = block["type"]
        if kind == "tool_call":
            calls.append(
                {
                    "id": block["tool_call_id"],
                    "source_index": block.get("index", len(calls)),
                    "name": block["name"],
                    "arguments": block["arguments"],
                }
            )
        elif kind == "text":
            content.append({"type": "text", "text": block["text"]})
        elif kind == "tool_result":
            result = {
                "tool_call_id": block["tool_call_id"],
                "tool_name": block["name"],
                "is_error": block.get("is_error", False),
            }
            if block.get("producer") == "driver":
                result["producer"] = {"kind": "driver", "driver_id": block.get("driver_id")}
            value = block["result"]
            body = value.get("content", value) if isinstance(value, dict) else value
            if isinstance(body, list):
                content.extend(b for b in body if isinstance(b, dict))
            else:
                content.append(
                    {
                        "type": "text",
                        "text": body
                        if isinstance(body, str)
                        else json.dumps(body, ensure_ascii=False),
                    }
                )
        else:
            content.append(dict(block))
    return {
        "role": role,
        "semantic_tag": semantic_tag,
        "semantic_attributes": attributes,
        "content": content,
        "tool_calls": calls,
        "tool_result": result,
        "reasoning_content": message.reasoning_text or "",
        "provider_continuation": message.continuation,
    }
