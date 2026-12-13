"""Capture the prepared provider input and resolve its immutable history references on demand."""

import base64
import json
from collections.abc import Mapping
from dataclasses import asdict, replace
from typing import Any, cast

from ouro.kernel.context import ContextBudget, PreparedRequest
from ouro.kernel.message import AtomicFrame, MessageRecord
from ouro.kernel.ports.storage import ResourceStorePort, SessionQueryPort
from ouro.kernel.provider_input import provider_message, provider_order, provider_tool
from ouro.kernel.values import JsonObject


def _tokens(text: str) -> int:
    ascii_count = len(text) if text.isascii() else len(text.encode("ascii", "ignore"))
    return (ascii_count + 3) // 4 + len(text) - ascii_count


def _estimate(message: dict[str, Any]) -> int:
    protocol = {key: message[key] for key in ("role", "tool_calls", "tool_result")}
    return (
        4
        + _tokens(json.dumps(protocol, ensure_ascii=False, sort_keys=True))
        + sum(
            _tokens(block["text"])
            if block["type"] == "text"
            else _tokens(json.dumps(block, ensure_ascii=False))
            if block["type"] == "skill_activation"
            else 2048
            for block in message["content"]
        )
        + max(
            _tokens(message["reasoning_content"]),
            _tokens(json.dumps(message["provider_continuation"], ensure_ascii=False))
            if message["provider_continuation"]
            else 0,
        )
    )


def _skeleton(message: dict[str, Any], source: MessageRecord | None) -> dict[str, Any]:
    if source is None:
        return {"literal": message}
    original = provider_message(source)
    blocks: list[int | dict[str, Any]] = []
    for index, (value, before) in enumerate(
        zip(message["content"], original["content"], strict=True)
    ):
        resource_id = before.get("resource_id") or before.get("ref")
        if value == before and not source.meta.get("upload_blocks"):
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
) -> tuple[PreparedRequest, int, tuple[int, ...]]:
    sources = {m.message_id: m for m in history if m.kind != "summary"}
    tools = [provider_tool(t) for t in request.tools]
    fixed = _tokens(request.system_prompt) + sum(
        _tokens(json.dumps(t, ensure_ascii=False, separators=(",", ":"))) for t in tools
    )
    total = fixed
    request = replace(
        request, frames=tuple(AtomicFrame(provider_order(f.messages)) for f in request.frames)
    )
    skeletons = []
    frame_sizes = []
    for frame in request.frames:
        start = total
        for message in frame.messages:
            value = provider_message(message)
            total += _estimate(value)
            skeletons.append(_skeleton(value, sources.get(message.message_id)))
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
    sources: Mapping[str, MessageRecord],
    resources: ResourceStorePort,
    session_id: str,
) -> dict[str, Any]:
    if "literal" in skeleton:
        return cast(dict[str, Any], skeleton["literal"])
    original = provider_message(sources[skeleton["message_id"]])
    content = []
    for block in skeleton["content"]:
        if isinstance(block, int):
            content.append(original["content"][block])
        elif resource := block.get("resource_id"):
            with resources.open(session_id, resource) as stream:
                data = base64.b64encode(stream.read()).decode("ascii")
            mime = block["media_type"]
            prefix = block.get("uri_prefix") or f"data:{mime};base64"
            content.append({"type": block["type"], "media_type": mime, "uri": f"{prefix},{data}"})
        else:
            content.append(block)
    return (
        original
        | {k: skeleton[k] for k in ("role", "semantic_tag", "semantic_attributes")}
        | {"content": content}
    )


def inspect_request(
    query: SessionQueryPort, resources: ResourceStorePort, session_id: str, *, content: bool
) -> dict[str, Any]:
    latest = query.get_latest_request(session_id, include_messages=content)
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
        sources = {m.message_id: m for m in latest.messages}
        output["provider_context"] = manifest | {
            "messages": [
                _materialize(item, sources, resources, session_id) for item in manifest["messages"]
            ]
        }
    return output
