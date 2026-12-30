"""Capture the prepared provider input and resolve its immutable history references on demand."""

import json
from collections.abc import Iterator
from dataclasses import asdict, replace
from typing import Any, cast

from ouro.kernel.content import MEDIA_CONTENT_COST
from ouro.kernel.context import ContextBudget, PreparedRequest
from ouro.kernel.dialogue import project_provider_messages
from ouro.kernel.message import AtomicFrame, MessageMeta, MessageRecord
from ouro.kernel.ports.storage import ContextQueryPort, ResourceStorePort
from ouro.kernel.provider_input import (
    ModelMessage,
    content_part,
    message_fields,
    model_message,
    provider_message,
    provider_order,
    provider_tool,
    visible_messages,
)
from ouro.kernel.values import JsonObject

from .history import HistoryPrefix, RunHistory
from .media import resource_uri


def _tokens(text: str) -> int:
    ascii_count = len(text) if text.isascii() else len(text.encode("ascii", "ignore"))
    return (ascii_count + 3) // 4 + len(text) - ascii_count


def _protocol_tokens(role: str, calls: list, result: dict | None) -> int:
    protocol = {"role": role, "tool_calls": calls, "tool_result": result}
    return 4 + _tokens(json.dumps(protocol, ensure_ascii=False, sort_keys=True))


_TEXT_OVERHEAD = {
    role: _protocol_tokens(role, [], None)
    for role in ("user", "assistant", "system", "harness", "tool_result")
}


def _estimate(message: dict[str, Any]) -> int:
    role, calls, result = message["role"], message["tool_calls"], message["tool_result"]
    return (
        (_protocol_tokens(role, calls, result) if calls or result else _TEXT_OVERHEAD[role])
        + sum(
            _tokens(block["text"])
            if block["type"] == "text"
            else _tokens(json.dumps(block, ensure_ascii=False))
            if block["type"] == "skill_activation"
            else MEDIA_CONTENT_COST
            for block in message["content"]
        )
        + max(
            _tokens(message["reasoning_content"]),
            _tokens(json.dumps(message["provider_continuation"], ensure_ascii=False))
            if message["provider_continuation"]
            else 0,
        )
    )


def projection_options(provider: object) -> JsonObject:
    return {
        "inline_system": getattr(
            getattr(provider, "model", None), "supports_inline_system_messages", False
        ),
        "contextual_media": getattr(getattr(provider, "provider", None), "contextual_media", False),
    }


def _visible(message: ModelMessage, options: JsonObject) -> Iterator[dict[str, Any]]:
    if message.role == "tool_result":
        _, rows = project_provider_messages(
            [message],
            system_prompt="",
            supports_inline_system_messages=bool(options.get("inline_system")),
            contextual_media=bool(options.get("contextual_media")),
        )
        yield from map(message_fields, rows)
    else:
        yield from map(
            message_fields,
            visible_messages(
                message, supports_inline_system_messages=bool(options.get("inline_system"))
            ),
        )


def _message_tokens(message: MessageRecord, options: JsonObject) -> int:
    if isinstance(message.content, str) and not (
        message.continuation or message.role == "harness" or message.meta.semantic_tag
    ):
        return (
            _TEXT_OVERHEAD[message.role]
            + _tokens(message.content)
            + _tokens(message.reasoning_text or "")
        )
    return sum(_estimate(item) for item in _visible(model_message(message), options))


def _skeleton(message: dict[str, Any], source: MessageRecord) -> dict[str, Any]:
    original = provider_message(source)
    blocks: list[int | dict[str, Any]] = []
    for index, (value, before) in enumerate(
        zip(message["content"], original["content"], strict=True)
    ):
        resource_id = before.get("resource_id")
        if value == before and not source.meta.upload_blocks:
            blocks.append(index)
        elif resource_id and value.get("type") in {"image", "audio", "video"}:
            blocks.append(
                {
                    "resource_id": resource_id,
                    "media_type": value["media_type"],
                    "type": value["type"],
                    **({"uri_prefix": before["uri_prefix"]} if before.get("uri_prefix") else {}),
                }
            )
        else:
            blocks.append(value)
    return {
        "message_id": source.message_id,
        "content": blocks,
        "role": message["role"],
        "semantic_tag": message["semantic_tag"],
        "semantic_attributes": message["semantic_attributes"],
    }


def record_input(
    request: PreparedRequest,
    history: tuple[MessageRecord, ...],
    budget: ContextBudget | None = None,
    *,
    run_history: RunHistory | None = None,
) -> tuple[PreparedRequest, int, tuple[int, ...]]:
    options = request.header.context
    tools = [provider_tool(t) for t in request.tools]
    fixed = _tokens(request.system_prompt) + sum(
        _tokens(json.dumps(t, ensure_ascii=False, separators=(",", ":"))) for t in tools
    )
    prefix = run_history.prefix if run_history else HistoryPrefix()
    total = fixed + sum(prefix.sizes)
    frame_sizes = list(prefix.sizes)
    offset = len(frame_sizes)
    skeletons = [item.copy() for item in prefix.manifest]
    count = prefix.message_count
    last_seq = history[count - 1].seq if count and "through_message_id" in skeletons[-1] else 0
    pending = history[count:]
    sources = {m.message_id: m for m in pending if m.seq > 0}
    tail = request.frames[offset:]
    if any(isinstance(m.content, list) for m in pending):
        # Only an intervening third message can separate a tool call from its receipt.
        tail = tuple(
            AtomicFrame(provider_order(f.messages)) if len(f.messages) > 2 else f for f in tail
        )
        request = replace(request, frames=request.frames[:offset] + tail)
    for index, frame in enumerate(tail, offset):
        if run_history and not run_history.can_reuse(index, frame):
            run_history.prefix = HistoryPrefix(
                tuple(frame_sizes), count, tuple(item.copy() for item in skeletons)
            )
            run_history = None
        start = total
        for message in frame.messages:
            source = sources.get(message.message_id)
            count += 1
            # Only unchanged, persisted messages can be recovered directly from the ledger.
            if source is message and not message.meta.upload_blocks:
                if last_seq and message.seq == last_seq + 1:
                    skeletons[-1]["through_message_id"] = message.message_id
                else:
                    skeletons.append(
                        {"message_id": message.message_id, "through_message_id": message.message_id}
                    )
                last_seq = message.seq
                total += _message_tokens(message, options)
            else:
                last_seq = 0
                model = model_message(message)
                total += sum(_estimate(v) for v in _visible(model, options))
                if source is None:
                    skeletons.append(
                        {
                            "literal": {
                                "role": message.role,
                                "content": message.content,
                                "meta": asdict(message.meta),
                                "reasoning_text": message.reasoning_text,
                                "continuation": message.continuation,
                            }
                        }
                    )
                else:
                    skeletons.append(_skeleton(message_fields(model), source))
        frame_sizes.append(total - start)
    data = request.header.context | {
        "manifest": {"system_prompt": request.system_prompt, "tools": tools, "messages": skeletons},
        "metrics": {
            "estimated_input_tokens": total,
            "estimated_fixed_tokens": fixed,
            "budget": asdict(budget) if budget else None,
        },
    }
    return (
        replace(request, header=replace(request.header, context=cast(JsonObject, data))),
        fixed,
        tuple(frame_sizes),
    )


def _materialize(
    skeleton: dict[str, Any],
    sources: Iterator[MessageRecord],
    resources: ResourceStorePort,
    session_id: str,
) -> Iterator[ModelMessage]:
    if "literal" in skeleton:
        literal = skeleton["literal"]
        yield model_message(MessageRecord(**(literal | {"meta": MessageMeta(**literal["meta"])})))
        return
    source = next(sources, None)
    if source is None or source.message_id != skeleton["message_id"]:
        raise ValueError("Missing request message")
    if "through_message_id" in skeleton:
        while source is not None:
            yield model_message(source)
            if source.message_id == skeleton["through_message_id"]:
                return
            source = next(sources, None)
        raise ValueError("Incomplete request history")
    original = model_message(source)
    content = []
    for block in skeleton["content"]:
        if isinstance(block, int):
            content.append(original.content[block])
        elif resource := block.get("resource_id"):
            uri = resource_uri(
                resources, session_id, resource, block["media_type"], block.get("uri_prefix")
            )
            content.append(
                content_part({"type": block["type"], "media_type": block["media_type"], "uri": uri})
            )
        else:
            content.append(content_part(block))
    yield replace(
        original,
        content=content,
        role=skeleton["role"],
        semantic_tag=skeleton["semantic_tag"],
        semantic_attributes=skeleton["semantic_attributes"],
    )


def inspect_request(
    query: ContextQueryPort, resources: ResourceStorePort, session_id: str, *, content: bool
) -> dict[str, Any]:
    latest = (
        query.get_latest_request(session_id, include_messages=True)
        if content
        else query.get_latest_request_status(session_id)
    )
    if latest is None:
        return {"context_status": None}
    header = latest.header
    usage = header.usage
    output: dict[str, Any] = {
        "context_status": {
            "context_id": header.request_id,
            "run_id": latest.run_id,
            "session_id": session_id,
            "prepared_at": header.created_at.isoformat(),
            "completed_at": latest.settlement.at.isoformat()
            if latest.settlement and not latest.settlement.interrupted
            else None,
            "interrupted_at": latest.settlement.at.isoformat()
            if latest.settlement and latest.settlement.interrupted
            else None,
            "response_message_id": latest.settlement.response_id if latest.settlement else None,
            "metrics": header.context["metrics"],
            "model_route": header.model_route,
            "provider_id": usage.provider if usage else None,
            "endpoint_id": usage.endpoint_id if usage else None,
            "model_id": usage.model if usage else None,
            "active_compaction_id": header.context["previous_id"],
            "provider_reported_input_tokens": usage.input_tokens if usage else None,
            "provider_reported_cache_read_tokens": usage.cache_read_tokens if usage else None,
        },
    }
    if content:
        manifest = cast(dict[str, Any], header.context["manifest"])
        sources = iter(latest.messages)
        prompt, dialogue = project_provider_messages(
            (
                m
                for item in manifest["messages"]
                for m in _materialize(item, sources, resources, session_id)
            ),
            system_prompt=manifest["system_prompt"],
            supports_inline_system_messages=bool(header.context.get("inline_system")),
            contextual_media=bool(header.context.get("contextual_media")),
        )
        output["provider_context"] = manifest | {
            "system_prompt": prompt,
            "messages": [message_fields(m) for m in dialogue],
        }
    return output
